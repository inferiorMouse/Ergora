"""A write attempt is durable before the single native POST; observations cannot acknowledge it."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest
from fixtures.issues_support import (
    issue_comment as comment,
)

import ergora.configuration.projects as projects
import ergora.interfaces.cli as cli
import ergora.issues.application as issues
import ergora.issues.backends as issue_backends
import ergora.issues.writebacks as issue_writebacks
import ergora.operations.backups as backups
from ergora.storage.assets import canonical_sha256 as identity
from ergora.storage.state import State


def test_candidate_comment_commits_attempt_before_post_and_retains_exact_receipt(candidate):
    state, digest = candidate.state, candidate.digest
    intent = candidate.prepared['intent']
    assert '/close' not in intent['body'] and '@everyone' not in intent['body'] and '@mention' not in intent['body']
    assert '\\u0040mention' in intent['body']
    assert '__candidate__' not in intent['body'] and '\\u005f\\u005fcandidate\\u005f\\u005f' in intent['body']
    assert issue_writebacks.prepare(state, 'demo', 'task', candidate.revision,
        run_id='original-run', candidate_sha='6' * 40) == candidate.prepared
    original_write = candidate.on_write

    def durable_write():
        # This fresh CLI process can read the committed attempt while the server
        # is handling the first POST, before any native comment is created.
        process = subprocess.run([sys.executable, '-m', 'ergora', '--home', str(state.root),
            'project', 'issue', 'writeback-status', 'demo', digest], capture_output=True, text=True, check=True)
        checkpoint = json.loads(process.stdout)
        assert checkpoint['status'] == 'unknown' and checkpoint['attempt']['intent_sha256'] == digest
        assert candidate.notes == []
        original_write()

    candidate.on_write = durable_write
    acknowledged = issue_writebacks.send(state, 'demo', digest, candidate.revision, confirm=True)
    assert acknowledged['status'] == 'acknowledged'
    assert acknowledged['result']['native']['comment']['body'] == intent['body']
    assert candidate.notes[0]['body'] == intent['body']
    before = len(candidate.calls)
    assert issue_writebacks.send(State(state.root), 'demo', digest, candidate.revision, confirm=True) == acknowledged
    assert issue_writebacks.status(state, 'demo', digest) == acknowledged and len(candidate.calls) == before
    assert issues.snapshot(state, 'demo', candidate.saved['sha256']) == candidate.saved


def test_lost_response_matching_copy_edit_and_delete_remain_unknown(candidate):
    candidate.drop_write = True
    first = issue_writebacks.send(candidate.state, 'demo', candidate.digest, candidate.revision, confirm=True)
    assert first['status'] == 'unknown' and len(candidate.notes) == 1
    native = candidate.notes[0]
    unique = issue_writebacks.observe(State(candidate.state.root), 'demo', candidate.digest)
    assert unique['status'] == 'unknown' and unique['latest_observation']['document']['matching_ids'] == [71]
    assert unique['latest_observation']['document']['proves_original_attempt'] is False
    candidate.notes.append(comment(candidate, candidate.provider, native['body'], id=72,
        **({'url': candidate.url + '/repos/team/repo/issues/comments/72'} if candidate.provider == 'github' else {})))
    observation = issue_writebacks.observe(State(candidate.state.root), 'demo', candidate.digest)
    assert observation['status'] == 'unknown'
    assert observation['latest_observation']['document']['matching_ids'] == [71, 72]
    native['body'] = 'Edited by a human'
    changed = issue_writebacks.observe(candidate.state, 'demo', candidate.digest, comment_id='71')
    assert changed['latest_observation']['document']['matching_ids'] == [] and changed['status'] == 'unknown'
    candidate.notes.clear()
    missing = issue_writebacks.observe(candidate.state, 'demo', candidate.digest, comment_id='71')
    assert missing['latest_observation']['document']['coverage'] == 'incomplete'
    empty = issue_writebacks.observe(candidate.state, 'demo', candidate.digest)
    assert empty['status'] == 'unknown' and empty['latest_observation']['document']['native']['comments'] == []
    assert empty['latest_observation']['document']['proves_original_attempt'] is False
    issue_writebacks.send(candidate.state, 'demo', candidate.digest, candidate.revision, confirm=True)
    assert len([call for call in candidate.calls if call['method'] == 'POST']) == 1


@pytest.mark.parametrize('window', ['before-send', 'after-response'])
def test_interruption_after_attempt_never_opens_a_retry_slot(candidate, monkeypatch, window):
    original = issue_backends.IssueBackend.create_comment

    def interrupt(self, *args):
        if window == 'after-response':
            original(self, *args)
        raise SystemExit('Interrupted after durable attempt')

    monkeypatch.setattr(issue_backends.IssueBackend, 'create_comment', interrupt)
    with pytest.raises(SystemExit):
        issue_writebacks.send(candidate.state, 'demo', candidate.digest, candidate.revision, confirm=True)
    recovered = issue_writebacks.send(State(candidate.state.root), 'demo', candidate.digest, candidate.revision, confirm=True)
    assert recovered['status'] == 'unknown' and recovered['result'] is None
    assert len([call for call in candidate.calls if call['method'] == 'POST']) == (window == 'after-response')


@pytest.mark.parametrize('drift', ['actor', 'native-issue', 'tracker-binding'])
def test_changed_authority_or_native_target_is_blocked_before_attempt(candidate, drift):
    revision = candidate.revision
    if drift == 'actor':
        candidate.actor_id = 13
    elif drift == 'native-issue':
        candidate.issue_document['id'] = 9999
    else:
        binding = candidate.state.project('demo')['bindings']['tracker']
        projects.bind(candidate.state, 'demo', 'tracker', {**binding, 'project': 'other/repo'}, revision)
        revision += 1
    with pytest.raises(ValueError, match='actor changed|native target|binding changed'):
        issue_writebacks.send(candidate.state, 'demo', candidate.digest, revision, confirm=True)
    assert issue_writebacks.status(candidate.state, 'demo', candidate.digest)['status'] == 'prepared'
    assert not any(call['method'] == 'POST' for call in candidate.calls)


def test_unrelated_agent_revision_does_not_retarget_or_block_the_same_candidate(candidate):
    projects.bind(candidate.state, 'demo', 'reviewer', {'tool': 'codex', 'model': 'unrelated-model', 'sandbox': 'read-only'}, candidate.revision)
    with pytest.raises(ValueError, match='revision changed'):
        issue_writebacks.send(candidate.state, 'demo', candidate.digest, candidate.revision, confirm=True)
    sent = issue_writebacks.send(candidate.state, 'demo', candidate.digest, candidate.revision + 1, confirm=True)
    assert sent['status'] == 'acknowledged' and sent['intent'] == candidate.prepared['intent']


def test_revision_change_while_post_pending_records_verified_receipt_and_never_resends(candidate):
    original = candidate.on_write

    def revision_during_post():
        original()
        projects.bind(candidate.state, 'demo', 'reviewer',
                      {'tool': 'codex', 'model': 'concurrent-revision', 'sandbox': 'read-only'}, candidate.revision)

    candidate.on_write = revision_during_post
    acknowledged = issue_writebacks.send(candidate.state, 'demo', candidate.digest, candidate.revision, confirm=True)
    assert acknowledged['status'] == 'acknowledged'
    assert acknowledged['result'] is not None and len(candidate.notes) == 1
    assert issue_writebacks.status(candidate.state, 'demo', candidate.digest) == acknowledged
    calls = len(candidate.calls)
    assert issue_writebacks.send(State(candidate.state.root), 'demo', candidate.digest,
                                candidate.revision + 1, confirm=True) == acknowledged
    assert len(candidate.calls) == calls


@pytest.mark.parametrize('graft', ['different-route', 'different-snapshot'])
def test_self_consistent_cross_issue_intents_cannot_retarget_the_original_task(candidate, tmp_path, graft):
    state = candidate.state
    intent = deepcopy(candidate.prepared['intent'])
    if graft == 'different-route':
        intent['source'].update(issue_id='8', native_id=9002)
    else:
        candidate.issue_document.update(id=9002, **({'number': 8} if candidate.provider == 'github' else {'iid': 8}))
        other = issues.capture(state, 'demo', '8', candidate.revision)['snapshot']
        intent['source'] = issue_writebacks._source(other)
    # Re-seal the incorrect record deliberately: a hash-only check would pass.
    intent['scope_sha256'] = issue_writebacks._scope(intent)
    intent['body'] = issue_writebacks._body(intent)
    digest = identity(intent)
    with state.connect() as db:
        db.execute('DELETE FROM issue_writebacks')
        db.execute('INSERT INTO issue_writebacks(project,sha,scope,document) VALUES (?,?,?,?)',
                   ('demo', digest, intent['scope_sha256'], json.dumps(intent)))
    if graft == 'different-route':
        with pytest.raises(ValueError, match='original source snapshot'):
            issue_writebacks.status(state, 'demo', digest)
        with pytest.raises(ValueError, match='original source snapshot'):
            backups.create(state.root, tmp_path / 'rejected-backup', offline=True)
    else:
        with pytest.raises(ValueError, match='Original task source'):
            issue_writebacks.send(state, 'demo', digest, candidate.revision, confirm=True)
    assert not any(call['method'] == 'POST' for call in candidate.calls)


@pytest.mark.parametrize('writer', ['gitlab'], indirect=True)
def test_missing_gitlab_visibility_in_201_cannot_be_acknowledged(candidate):
    original = candidate.on_write
    def incomplete():
        original()
        del candidate.notes[0]['system']
        del candidate.notes[0]['internal']
        candidate.raw = json.dumps(candidate.notes[0]).encode()
    candidate.on_write = incomplete
    result = issue_writebacks.send(candidate.state, 'demo', candidate.digest, candidate.revision, confirm=True)
    assert result['status'] == 'unknown' and result['result'] is None and len(candidate.notes) == 1


def test_backup_roundtrip_preserves_ack_and_later_drift_without_rewriting_receipt(candidate, tmp_path):
    acknowledged = issue_writebacks.send(candidate.state, 'demo', candidate.digest, candidate.revision, confirm=True)
    candidate.notes[0]['body'] = 'Human edit'
    observed = issue_writebacks.observe(candidate.state, 'demo', candidate.digest, comment_id='71')
    assert observed['status'] == 'acknowledged' and observed['result'] == acknowledged['result']
    backup = tmp_path / 'backup'
    saved = backups.create(candidate.state.root, backup, offline=True)
    assert saved['issue_writebacks'] == 1 and saved['issue_writeback_observations'] == 1
    candidate.state.root.rename(tmp_path / 'original-state')
    backups.restore(candidate.state.root, backup, offline=True)
    assert issue_writebacks.status(State(candidate.state.root), 'demo', candidate.digest) == observed


def test_parallel_confirmations_have_one_native_post(candidate):
    def send():
        return issue_writebacks.send(State(candidate.state.root), 'demo', candidate.digest, candidate.revision, confirm=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: send(), range(2)))
    assert {item['status'] for item in results} <= {'unknown', 'acknowledged'}
    assert issue_writebacks.status(candidate.state, 'demo', candidate.digest)['status'] == 'acknowledged'
    assert len([call for call in candidate.calls if call['method'] == 'POST']) == 1


@pytest.mark.parametrize('fault', ['author', 'truncated-response'])
def test_created_comment_with_unconfirmed_response_never_becomes_ack(candidate, fault):
    original = candidate.on_write
    def unconfirmed():
        original()
        if fault == 'author':
            key = 'user' if candidate.provider == 'github' else 'author'
            candidate.notes[0][key]['id'] = 13
            candidate.raw = json.dumps(candidate.notes[0]).encode()
        else:
            candidate.declared_length = len(candidate.raw) + 20
    candidate.on_write = unconfirmed
    result = issue_writebacks.send(candidate.state, 'demo', candidate.digest, candidate.revision, confirm=True)
    assert result['status'] == 'unknown' and result['result'] is None and len(candidate.notes) == 1
    assert issue_writebacks.send(State(candidate.state.root), 'demo', candidate.digest, candidate.revision, confirm=True) == result


def test_cli_and_protected_http_share_the_same_saved_intent(candidate, capsys):
    pytest.importorskip('fastapi')
    from fastapi.testclient import TestClient

    from ergora.interfaces.http.web import create_app

    command = ['--home', str(candidate.state.root), 'project', 'issue', 'writeback-prepare', 'demo', 'task',
               '--revision', str(candidate.revision), '--run-id', 'original-run', '--candidate-sha', '6' * 40]
    assert cli.main(command) == 0
    assert json.loads(capsys.readouterr().out)['intent_sha256'] == candidate.digest
    base = '/api/projects/demo/issue-writebacks/' + candidate.digest
    headers = {'X-Ergora-Request': '1', 'Origin': 'http://127.0.0.1'}
    with TestClient(create_app(candidate.state.root), base_url='http://127.0.0.1') as client:
        assert client.post(base + '/send', json={'revision': candidate.revision, 'confirm': True}).status_code == 403
        assert client.post(base + '/send', json={'revision': candidate.revision, 'confirm': True},
                           headers={**headers, 'Origin': 'https://other.invalid'}).status_code == 403
        rejected = client.post(base + '/send', json={'revision': candidate.revision, 'confirm': False}, headers=headers)
        assert rejected.status_code == 400 and candidate.notes == []
        sent = client.post(base + '/send', json={'revision': candidate.revision, 'confirm': True}, headers=headers)
        assert sent.status_code == 200 and sent.json()['status'] == 'acknowledged'
        assert client.get(base).json() == sent.json()
        observed = client.post(base + '/observe', json={'comment_id': '71'}, headers=headers)
        assert observed.status_code == 200 and observed.json()['latest_observation']['document']['matching_ids'] == [71]
    assert len([call for call in candidate.calls if call['method'] == 'POST']) == 1


def test_native_comment_identity_and_fixed_authentication_context(writer, monkeypatch):
    backend = writer.backend
    assert backend.current_actor() == 12
    monkeypatch.setenv('ERGORA_FIXTURE_ISSUE_TOKEN', 'replacement-token')
    response = backend.create_comment('7', 9001, '原候选。')
    assert response['http_status'] == 201 and response['comment']['body'] == '原候选。'
    assert response['comment']['id'] == 71 and response['comment']['actor_id'] == 12
    assert backend.read_comment('7', 9001, '71')['comments'] == [response['comment']]
    assert backend.list_comments('7', 9001)['comments'] == [response['comment']]
    posts = [call for call in writer.calls if call['method'] == 'POST']
    assert len(posts) == 1 and posts[0]['body'] == {'body': '原候选。'}
    expected = '/repos/team/repo/issues/7/comments' if writer.provider == 'github' else '/api/v4/projects/team%2Fsub%2Frepo/issues/7/notes'
    assert posts[0]['path'] == expected
    header = 'Authorization' if writer.provider == 'github' else 'Private-Token'
    assert all('original-fixture-token' in call['headers'][header] for call in writer.calls)


def test_lost_response_is_one_post_and_does_not_follow_a_redirect(writer):
    writer.backend.current_actor()
    writer.drop_write = True
    with pytest.raises(ValueError, match='unavailable'):
        writer.backend.create_comment('7', 9001, 'original')
    assert len(writer.notes) == 1 and len([call for call in writer.calls if call['method'] == 'POST']) == 1
    writer.drop_write = False
    writer.on_write = lambda: (setattr(writer, 'status', 307), setattr(writer, 'headers', {'Location': writer.url + '/unexpected'}))
    with pytest.raises(ValueError, match='HTTP 307'):
        writer.backend.create_comment('7', 9001, 'another')
    assert not any(call['path'] == '/unexpected' for call in writer.calls)


def test_comments_pagination_never_follows_untrusted_links_and_rejects_wrong_issue(writer):
    backend = writer.backend
    backend.current_actor()
    path = backend.api_url + backend.comment_path('7')
    original = writer.on_read

    def paged():
        original()
        writer.headers = {'Link': '<' + path + '?per_page=100&page=2>; rel="next"'}
        if writer.provider == 'gitlab':
            writer.raw = json.dumps([comment(writer, 'gitlab', system=True)]).encode()
            writer.headers['X-Next-Page'] = '2'

    writer.on_read = paged
    page = backend.list_comments('7', 9001)
    assert page['next_page'] == 2
    if writer.provider == 'gitlab':
        assert page['comments'][0]['ordinary'] is False
    calls = len(writer.calls)
    writer.on_read = lambda: (original(), setattr(writer, 'headers', {'Link': '<https://other.invalid/comments?per_page=100&page=2>; rel="next"'}))
    with pytest.raises(ValueError, match='changed the target'):
        backend.list_comments('7', 9001)
    assert len(writer.calls) == calls + 1
    wrong = comment(writer, writer.provider)
    wrong.update(issue_url=writer.url + '/repos/team/repo/issues/8') if writer.provider == 'github' else wrong.update(noteable_id=9999)
    writer.notes = [wrong]
    writer.on_read = original
    with pytest.raises(ValueError, match='different issue target'):
        backend.read_comment('7', 9001, '71')


def test_unknown_writeback_emits_recovery_hint_without_altering_prepared_or_acknowledged(candidate, capsys):
    import re
    import shlex

    prepared = issue_writebacks.status(candidate.state, 'demo', candidate.digest)
    assert prepared['status'] == 'prepared' and 'recovery_hint' not in prepared

    original = candidate.on_write

    def unconfirmed():
        original()
        candidate.declared_length = len(candidate.raw) + 20

    candidate.on_write = unconfirmed
    unknown = issue_writebacks.send(candidate.state, 'demo', candidate.digest, candidate.revision, confirm=True)
    assert unknown['status'] == 'unknown'
    hint = unknown['recovery_hint']
    assert 'writeback-status' in hint and 'writeback-observe' in hint and 'Do not prepare a replacement' in hint
    assert 'saves a new observation' in hint
    assert issue_writebacks.status(candidate.state, 'demo', candidate.digest)['recovery_hint'] == hint

    # Only zero-write `writeback-status` is suggested as a runnable command, and running it leaves DB byte-identical.
    parser = cli.parser()
    cmds = re.findall(r'`(ergora [^`]+)`', hint)
    assert len(cmds) == 1
    tokens = shlex.split(cmds[0])[1:]
    args = parser.parse_args(tokens)
    assert args.command == 'issue' and args.operation == 'writeback-status'

    db_path = candidate.state.root / 'ergora.sqlite3'
    before_bytes = db_path.read_bytes()
    calls_before = len(candidate.calls)
    assert cli.main(['--home', str(candidate.state.root), *tokens]) == 0
    emitted = json.loads(capsys.readouterr().out)
    assert emitted['status'] == 'unknown' and emitted['recovery_hint'] == hint
    assert db_path.read_bytes() == before_bytes and len(candidate.calls) == calls_before
