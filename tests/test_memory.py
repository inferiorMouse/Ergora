import json
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fixtures import workflow_support

import ergora.configuration.bindings as bindings
import ergora.configuration.projects as projects
import ergora.improvement.memory as memory
from ergora.issues.identity import tracker_identity
from ergora.issues.remote_readonly import build_readonly_binding
from ergora.storage.state import State


@pytest.fixture
def memories(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    state = State(tmp_path / "data")
    for project in ("alpha", "beta"):
        projects.create(state, project, repo)
    return state


def test_memory_scope_corrections_deletion_and_backup_restore(memories, tmp_path):
    state = memories
    source = {"uri": "git:docs/design.md", "revision": "commit-one"}
    first = memory.save(state, "alpha", "Use port 8000", source)
    assert memory.search(State(state.root), "alpha", "8000")["results"][0]["source"] == source
    child = subprocess.run([sys.executable, "-m", "ergora", "--home", str(state.root), "project", "memory", "search", "alpha", "8000"],
                           check=True, capture_output=True, text=True)
    assert json.loads(child.stdout)["results"][0]["id"] == first["id"]
    assert memory.search(state, "beta", "8000")["results"] == []
    memory.save(state, "alpha", "Use port 9000", {**source, "revision": "commit-two"}, first["id"], 1)
    assert memory.search(state, "alpha", "8000")["results"] == []
    with pytest.raises(ValueError, match="revision changed"):
        memory.save(state, "alpha", "stale edit", source, first["id"], 1)
    memory.restore(state, "alpha", first["id"], 1, 2)
    assert memory.search(state, "alpha", "8000")["results"]
    backup = tmp_path / "backup"
    shutil.copytree(state.root, backup)
    assert memory.search(State(backup), "alpha", "8000")["results"]
    memory.delete(state, "alpha", first["id"], 3)
    assert memory.records(state, "alpha") == []
    assert all(not v["text"] and not v["source"] for v in memory.history(state, "alpha", first["id"]))
    with pytest.raises(ValueError, match="cannot be restored"):
        memory.restore(state, "alpha", first["id"], 1, 4)
    with pytest.raises(ValueError, match="Unknown memory"):
        memory.history(state, "beta", first["id"])


def test_expiry_boundary_corrections_and_restoration_preserve_limits(memories, monkeypatch):
    state = memories
    clock = {"now": "2030-04-01T02:00:00+00:00"}
    monkeypatch.setattr(memory, "now", lambda: clock["now"])
    source = {"uri": "manual:measurement", "revision": "fixed-source"}
    permanent = memory.save(state, "alpha", "permanent observation", source)
    bounded = memory.save(state, "alpha", "bounded observation", source,
                          expires_at="2030-04-01T10:30:00+08:00")
    assert "expires_at" not in permanent
    assert bounded["expires_at"] == "2030-04-01T02:30:00+00:00"
    assert len(memory.search(state, "alpha", "observation")["results"]) == 2
    clock["now"] = bounded["expires_at"]
    assert memory.search(state, "alpha", "observation")["results"] == [permanent]
    catalog = memory.catalog(state, "alpha")
    assert catalog["observed_at"] == clock["now"]
    assert catalog["records"][0] == {"record": bounded, "validity": "expired"}
    assert memory.history(state, "alpha", bounded["id"]) == [bounded]
    corrected = memory.save(state, "alpha", "corrected observation", source, bounded["id"], 1)
    assert corrected["expires_at"] == bounded["expires_at"]
    assert memory.records(state, "alpha") == [permanent]
    with pytest.raises(ValueError, match="timezone"):
        memory.save(state, "alpha", "invalid limit", source, bounded["id"], 2,
                    expires_at="2030-04-01T03:00:00")
    assert len(memory.history(state, "alpha", bounded["id"])) == 2
    unlimited = memory.save(state, "alpha", "explicitly renewed", source, bounded["id"], 2, expires_at=None)
    assert "expires_at" not in unlimited and unlimited in memory.records(state, "alpha")
    restored = memory.restore(state, "alpha", bounded["id"], 1, 3)
    assert restored["expires_at"] == bounded["expires_at"] and restored["text"] == bounded["text"]
    assert memory.records(state, "alpha") == [permanent]
    memory.delete(state, "alpha", bounded["id"], 4)
    assert memory.catalog(state, "alpha")["records"][0]["validity"] == "deleted"
    with pytest.raises(ValueError, match="cannot be restored"):
        memory.restore(state, "alpha", bounded["id"], 1, 5)


def _tracker_binding(url: str) -> dict[str, str]:
    return {"tool": "github", "project": "octo/repo", "api_url": url}


@pytest.mark.parametrize("api_url", [
    "https://example.invalid/api?",
    "https://example.invalid/api#",
    "https://example.invalid:0/api",
    "https://example.invalid|other/api",
    "https://fixture-user:fixture-secret@example.invalid:bad/api",
])
def test_tracker_and_readonly_tool_reject_invalid_urls_without_exposing_credentials(api_url):
    with pytest.raises(ValueError) as identity_error:
        tracker_identity(_tracker_binding(api_url))
    with pytest.raises(ValueError) as readonly_error:
        build_readonly_binding("octo/repo", api_url=api_url, allow_custom_api_url=True)
    for error in (identity_error, readonly_error):
        assert api_url not in str(error.value)
        assert "fixture-user" not in str(error.value) and "fixture-secret" not in str(error.value)


def test_binding_rejects_credentials_before_schema_diagnostics():
    api_url = "https://fixture-user:fixture-secret@ host.invalid/\x00"
    with pytest.raises(ValueError) as refusal:
        bindings.validate_binding("tracker", _tracker_binding(api_url))
    assert "fixture-user" not in str(refusal.value) and "fixture-secret" not in str(refusal.value)
    assert refusal.value.__cause__ is None


def test_tracker_identity_retains_historical_api_spelling():
    binding = {"tool": "gitlab", "project": "Team/Sub/Repo", "api_url": "HTTPS://Git.Example.Test.:0443/api/v4///"}
    assert tracker_identity(binding) == {
        "provider": "gitlab", "project": "Team/Sub/Repo", "api_url": "HTTPS://Git.Example.Test.:0443/api/v4",
    }


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://tracker.example.com/api\r\nX-Hdr: 1",
        "https://tracker.example.com/a b",
        "https://tracker.example.com/api\t1",
        "https://tracker.example.com/api\x00",
        "https://tracker.example.com/api\x1f",
        "https://tracker.example.com/api\x7f",
        "https://tracker.example.com/api\x80",
        "https://tracker.example.com/api\x85",
        "https://tracker.example.com/api\x9f",
        " https://tracker.example.com/api",
        "https://tracker.example.com/api ",
        "https://tracker.example.com/api\u00a0",
        "https://tracker.example.com/api\u2028",
        "https://tracker.example.com/api\u2029",
        "",
    ],
)
def test_validate_tracker_binding_rejects_url_whitespace_and_control_characters(bad_url):
    with pytest.raises(ValueError, match="Tracker API requires HTTPS"):
        bindings.validate_binding("tracker", _tracker_binding(bad_url))


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://tracker.example.com/api?",
        "https://tracker.example.com/api#",
        "https://tracker.example.com/api?#",
        "https://tracker.example.com/api?/",
        "https://tracker.example.com/api#/",
        "https://tracker.example.com?",
        "https://tracker.example.com#",
        "https://tracker.example.com/api?k=v",
        "https://tracker.example.com/api#frag",
        "https://tracker.example.com/api\x80",
        "https://tracker.example.com/api\x9f",
        "https://api.example.test|backup/v1",
        "https://api.example.com\\evil/v1",
        "https://api_host.example.com/v1",
        "https://api<bad>.example.com/v1",
        "https://api{bad}.example.com/v1",
        "https://api^bad.example.com/v1",
        "https://api`bad.example.com/v1",
        "https://api\"bad.example.com/v1",
        "https://a..b.example.com/api",
        "https://.example.com/api",
        "https://example.com./api",
        "https://-example.com/api",
        "https://example-.com/api",
        f"https://{'a' * 64}.example.com/api",
        f"https://{'.'.join(['a' * 63] * 4)}/api",
        "https://999.999.999.999/api",
        "https://127.1/api",
        "https://0177.0.0.1/api",
        "https://2130706433/api",
        "https://api.example.\u212aom/api",
        "https://bücher.example.com/api",
        "https://::1/api",
        "https://[gggg::1]/api",
        "https://[::1|bad]/api",
        "https://[::1%eth0]/api",
        "https://[fe80::1%25eth0]/api",
        "https://[127.0.0.1]/api",
        "https://[::1]extra/api",
        "https://[::1/api",
        "https://@tracker.example.com/api",
        "https://:@tracker.example.com/api",
        "https://tracker.example.com:0/api",
        "https://[::1]:0/api",
        "https://tracker.example.com:/api",
        "https://[::1]:/api",
        "https://tracker.example.com:65536/api",
        "https://tracker.example.com:abc/api",
    ],
)
def test_validate_binding_rejects_empty_delimiters_malformed_hosts_c1_and_bad_ports(bad_url):
    with pytest.raises(ValueError, match="Tracker API requires HTTPS"):
        bindings.validate_binding("tracker", _tracker_binding(bad_url))


@pytest.mark.parametrize(
    "valid_url",
    [
        "https://tracker.example.com/api",
        "https://tracker.example.com/api/v1%20test%3Fok",
        "https://tracker.example.com:8443/api/v1%20test%3Fok%23frag",
        "https://127.0.0.1:8443/api",
        "https://[2001:db8::1]/api",
        "https://[2001:db8::1]:8443/api/v1%20test%3Fok",
        "https://xn--bcher-kva.example.com/api",
        "https://3com.example-1.com/api",
        "http://127.0.0.1:8080/api",
        "http://[::1]:8080/api",
        "http://localhost:8080/api",
        "http://localhost/api",
    ],
)
def test_validate_binding_accepts_valid_https_and_loopback_http_urls(valid_url):
    bindings.validate_binding("tracker", _tracker_binding(valid_url))


@pytest.fixture
def memory_retrospective(memories, tmp_path):
    from fixtures.workflow_support import make_evidence, readonly_proposal_manifest, text_evidence

    import ergora.evidence.handoff as handoff

    index, blobs = text_evidence(make_evidence(), ['A failed source observation; cost was not recorded.\r\n'])
    index['project'] = 'alpha'
    packet = tmp_path / 'source.zip'
    collected = handoff.create(index, lambda artifact: blobs[artifact['sha256']], packet)
    manifest = readonly_proposal_manifest(memories, tmp_path / 'manifest')
    record = memory.save(memories, 'alpha', '保留原始限定和完整项目知识。\r\n' * 500,
                         {'uri': 'manual:project', 'revision': 'r1'}, expires_at='2099-01-01T00:00:00Z')
    return memories, packet, record, {
        'packet_sha256': collected['sha256'], 'memory_id': record['id'], 'revision': record['revision'],
        'objective': 'Preserve original uncertainty in useful future project knowledge.',
        'manifest': manifest, 'instance': 'root/propose', 'destination': tmp_path / 'input',
        'max_prompt_bytes': 300000}


def memory_proposal(input_path, result_path, text):
    task = json.loads((input_path / 'task.txt').read_bytes())
    artifact = task['evidence']['artifacts'][0]
    proposal = {'schema_version': 1, 'evidence_sha256': task['evidence']['sha256'],
        'baseline_digest': task['baseline']['digest'],
        'observations': [{'claim': 'The source records one failed observation.', 'uncertainty': 'General applicability is unmeasured.',
            'citations': [{'job_id': artifact['job_id'], 'name': artifact['artifact']['name'], 'sha256': artifact['artifact']['sha256']}]}],
        'negative_results': ['Original failure retained.'], 'cost_and_uncertainty': 'Original cost unknown; no measured gain.',
        'candidate': None if text is None else {'text': text, 'hypothesis': 'Qualified knowledge may generalize better.',
            'applicability': 'This project and the stated source limitations.', 'evaluation_plan': 'Check a distinct holdout observation.'}}
    result_path.write_bytes(json.dumps({'summary': 'Source-bound proposal.', 'artifacts': {'response': json.dumps(proposal)}}).encode())
    return proposal


@pytest.mark.parametrize('creating', [False, True])
def test_memory_retrospective_exports_full_offline_text_for_original_save_and_restore(memory_retrospective, tmp_path, capsys, creating):
    import hashlib

    import ergora.definitions.workflows as workflows
    import ergora.improvement.retrospectives as retrospectives
    import ergora.interfaces.cli as cli

    state, packet, record, options = memory_retrospective
    if creating:
        options.update(memory_id=None, revision=0)
    before = memory.catalog(state, 'alpha')
    prepared = retrospectives.prepare_memory(state, 'alpha', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    frozen = workflows.inspect_input(options['destination'], material=True)
    task = json.loads((options['destination'] / 'task.txt').read_bytes())
    assert task['baseline']['record'] == (None if creating else record)
    assert task['evidence']['artifacts'][0]['text'].endswith('\r\n')
    for leaf in (item for item in frozen['composition']['instances'] if item['kind'] == 'agent'):
        assert all(resource['text'] in leaf['prompt'] for resource in leaf['resources'])
        assert not leaf['permissions']['write'] and not leaf['permissions']['shell'] and not leaf['permissions']['network']
    text = '\ufeff' + record['text'] + '这只是原观察；适用性和成本仍待验证。\r\n'
    result = tmp_path / 'result.json'
    memory_proposal(options['destination'], result, text)
    sha = hashlib.sha256(result.read_bytes()).hexdigest()
    packet.unlink()
    shutil.rmtree(options['manifest'])
    readback = retrospectives.inspect_input(options['destination'], project_id='alpha')
    assert readback['digest'] == prepared['digest'] and readback['retrospective_request'] == task
    unused = tmp_path / 'unused-state'
    assert cli.main(['--home', str(unused), 'workflow', 'plumbing', 'retrospective', 'check-memory', str(options['destination']), str(result),
                     '--result-sha256', sha]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked['input_digest'] == prepared['digest'] and not unused.exists()
    assert retrospectives.check_memory(options['destination'], result, project_id='alpha', input_digest=prepared['digest']) == checked
    assert checked['save']['source'] == {'uri': 'ergora-handoff:sha256:' + options['packet_sha256'],
                                       'revision': task['evidence']['sha256']}
    target = tmp_path / 'candidate'
    receipt = retrospectives.export_memory(options['destination'], result, target, result_sha256=sha,
                                           candidate_digest=checked['candidate_digest'], project_id='alpha', input_digest=prepared['digest'])
    assert (target / 'memory.txt').read_bytes() == text.encode('utf-8')
    assert json.loads((target / 'receipt.json').read_bytes()) == receipt
    assert memory.catalog(state, 'alpha')['records'] == before['records']
    save_args = ['--home', str(state.root), 'project', 'memory', 'save', 'alpha', '--text', str(target / 'memory.txt'),
                 '--source', checked['save']['source']['uri'], '--source-revision', checked['save']['source']['revision']]
    if not creating:
        save_args.extend(['--id', record['id'], '--revision', str(record['revision'])])
    assert cli.main(save_args) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved['text'] == text and saved['source'] == checked['save']['source']
    if creating:
        assert saved['revision'] == 1 and 'expires_at' not in saved and saved['id'] != record['id']
    else:
        assert saved['expires_at'] == record['expires_at']
        with pytest.raises(ValueError, match='revision changed'):
            memory.save(state, 'alpha', **checked['save'])
        restored = memory.restore(state, 'alpha', record['id'], record['revision'], saved['revision'])
        assert restored['text'] == record['text'] and restored['expires_at'] == record['expires_at']
    assert retrospectives.check_memory(options['destination'], result) == checked


@pytest.mark.parametrize('change', ['revision', 'deleted', 'expired'])
def test_memory_retrospective_observes_current_validity_after_source_io(memory_retrospective, monkeypatch, change):
    import ergora.evidence.handoff as handoff
    import ergora.improvement.retrospectives as retrospectives

    state, packet, record, options = memory_retrospective
    original = handoff.evidence

    def reading(*args, **kwargs):
        selected = original(*args, **kwargs)
        if change == 'revision':
            memory.save(state, 'alpha', 'A newer observation.', record['source'], record['id'], record['revision'])
        elif change == 'deleted':
            memory.delete(state, 'alpha', record['id'], record['revision'])
        else:
            monkeypatch.setattr(memory, 'now', lambda: record['expires_at'])
        return selected

    monkeypatch.setattr(handoff, 'evidence', reading)
    with pytest.raises(ValueError, match='changed, expired or was deleted'):
        retrospectives.prepare_memory(state, 'alpha', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    assert not options['destination'].exists()


@pytest.mark.parametrize('change,reason', [
    ('baseline', 'frozen source or baseline'), ('citation', 'citation is absent'),
    ('expiry', 'Retrospective proposal at /candidate'), ('source', 'Retrospective proposal at /candidate'),
    ('oversize', 'Retrospective proposal at /candidate'),
])
def test_memory_retrospective_rejects_misbound_or_authority_changing_results(memory_retrospective, tmp_path, capsys, change, reason):
    import ergora.improvement.retrospectives as retrospectives
    import ergora.interfaces.cli as cli

    state, packet, record, options = memory_retrospective
    retrospectives.prepare_memory(state, 'alpha', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    result = tmp_path / 'result.json'
    proposal = memory_proposal(options['destination'], result, 'A qualified proposed observation.')
    if change == 'baseline':
        proposal['baseline_digest'] = '0' * 64
    elif change == 'citation':
        proposal['observations'][0]['citations'][0]['sha256'] = '0' * 64
    elif change == 'expiry':
        proposal['candidate']['expires_at'] = None
    elif change == 'source':
        proposal['candidate']['source'] = record['source']
    else:
        proposal['candidate']['text'] = 'a' * 100001
    outer = json.loads(result.read_bytes())
    outer['artifacts']['response'] = json.dumps(proposal)
    result.write_bytes(json.dumps(outer).encode())
    unused = tmp_path / 'unused-state'
    assert cli.main(['--home', str(unused), 'workflow', 'plumbing', 'retrospective', 'check-memory', str(options['destination']), str(result)]) == 2
    captured = capsys.readouterr()
    assert not captured.out and reason in captured.err and not unused.exists()
    assert memory.history(state, 'alpha', record['id']) == [record]


def test_memory_retrospective_null_and_explicit_export_selection_cannot_overwrite_input_or_target(memory_retrospective, tmp_path):
    import hashlib

    import ergora.definitions.workflows as workflows
    import ergora.improvement.retrospectives as retrospectives

    state, packet, record, options = memory_retrospective
    prepared = retrospectives.prepare_memory(state, 'alpha', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    result = tmp_path / 'result.json'
    target = tmp_path / 'candidate'
    memory_proposal(options['destination'], result, None)
    sha = hashlib.sha256(result.read_bytes()).hexdigest()
    assert retrospectives.check_memory(options['destination'], result)['candidate_digest'] is None
    with pytest.raises(ValueError, match='no memory candidate'):
        retrospectives.export_memory(options['destination'], result, target, result_sha256=sha, candidate_digest='0' * 64)
    memory_proposal(options['destination'], result, 'The source supports only a qualified observation.')
    sha = hashlib.sha256(result.read_bytes()).hexdigest()
    checked = retrospectives.check_memory(options['destination'], result)
    for result_sha, digest, destination, reason in [
        ('0' * 64, checked['candidate_digest'], target, 'original bytes'),
        (sha, '0' * 64, target, 'explicitly selected'),
        (sha, checked['candidate_digest'], options['destination'] / 'candidate', 'frozen input'),
    ]:
        with pytest.raises(ValueError, match=reason):
            retrospectives.export_memory(options['destination'], result, destination,
                                         result_sha256=result_sha, candidate_digest=digest)
    target.mkdir()
    (target / 'preserve.txt').write_bytes(b'keep original\r\n')
    with pytest.raises(ValueError, match='new retrospective export'):
        retrospectives.export_memory(options['destination'], result, target,
                                     result_sha256=sha, candidate_digest=checked['candidate_digest'])
    assert {p.name: p.read_bytes() for p in target.iterdir()} == {'preserve.txt': b'keep original\r\n'}
    assert workflows.inspect_input(options['destination'])['digest'] == prepared['digest']
    assert memory.history(state, 'alpha', record['id']) == [record]
    assert not list(tmp_path.glob('.retrospective-memory-*'))


def _lesson_scope():
    return {"project": "alpha", "repo_identity": "checkout", "commit": "1" * 40,
            "applicability": {"workflow": "review@1.0.0", "platform": "linux"}}


def _lesson_observation(state, *, ambiguous=False, **changes):
    from datetime import UTC, datetime

    from ergora.storage.assets import canonical_sha256

    with state.transaction() as db:
        db.execute("INSERT OR IGNORE INTO autopilot_runs(run_id,project,status,document,updated_at) "
                   "VALUES ('original','alpha','failed','{}','now')")
    source = {"uri": "runs/attempt/stage-timing.json", "revision": "c" * 64}
    signal = {"category": "failure_signature", "signature": "invalid_structured_result", "attempt": "attempt",
              "conditions": "review on linux", "error_sha256": "e" * 64, "source": source, "ambiguous": ambiguous}
    body = {"verified": True, "terminal_status": "failed", "project": "alpha", "run_id": "original",
            "fencing_epoch": 1, "snapshot": "d" * 64, "repo_scope": _lesson_scope(), "evidence_sha256": source["revision"],
            "signals": [signal], "terminal_at": datetime.now(UTC).isoformat(), "wall_seconds": 600, "metered_tokens": 10000, **changes}
    return {**body, "projection_sha256": canonical_sha256(body)}


@pytest.mark.parametrize(("changes", "reason"), [
    ({"signals": [], "terminal_status": "completed"}, "no-eligible-signal"),
    ({"terminal_status": "completed"}, "no-eligible-signal"), ({"terminal_status": "running"}, "unsettled"),
    ({"verified": False}, "insufficient-evidence"), ({"already_distilled": True}, "duplicate"),
    ({"terminal_status": "stopped"}, "unsettled"), ({"metered_tokens": None}, "missing-metering"),
    ({"expires_at": "2000-01-01T00:00:00Z"}, "expired"), ({"evidence_sha256": "f" * 64}, "no-eligible-signal"),
    ({"signals": [], "reason": "arbitrary output"}, "insufficient-evidence"),
    ({"verified": False, "reason": ["not a code"]}, "insufficient-evidence"),
])
def test_no_lesson_needs_no_reservation_or_model(memories, changes, reason):
    from ergora.improvement import lessons

    evidence = _lesson_observation(memories, ambiguous=True, **changes)
    result = lessons.distill_lessons(memories, evidence, recheck=lambda: evidence,
                                     send=lambda _: pytest.fail("unexpected synthesis"))
    assert result == {"status": "no-new-lesson", "reason": reason}
    assert not memory.list_active_local(memories, "alpha")
    assert not (memories.root / "retrospectives").exists()


def test_duplicate_terminal_notifications_preserve_all_local_revisions(memories):
    from datetime import datetime, timedelta

    from ergora.improvement import lessons

    evidence = _lesson_observation(memories)
    def notify(_):
        return lessons.distill_lessons(memories, evidence, recheck=lambda: evidence, send=lambda _: pytest.fail("unexpected synthesis"))
    with ThreadPoolExecutor(4) as pool:
        deliveries = list(pool.map(notify, range(8)))
    assert [row["status"] for row in deliveries].count("recorded") == 1
    assert deliveries.count({"status": "no-new-lesson", "reason": "duplicate"}) == 7
    doc, = memory.list_active_local(memories, "alpha")
    assert doc["source"] == evidence["signals"][0]["source"]
    assert datetime.fromisoformat(doc["expires_at"]) - datetime.fromisoformat(evidence["terminal_at"]) == timedelta(days=30)
    lesson = memory.lesson_from_markdown(doc["text"], doc["source"])
    assert lesson and lesson["statement"] == "invalid_structured_result occurred under review on linux."
    memory.save(memories, "alpha", "corrected", doc["source"], doc["id"], 1)
    assert notify(None) == {"status": "no-new-lesson", "reason": "duplicate"}
    assert len(memory.history(memories, "alpha", doc["id"])) == 2
    memory.delete(memories, "alpha", doc["id"], 2)
    assert notify(None) == {"status": "no-new-lesson", "reason": "duplicate"}
    assert not memory.list_active_local(memories, "alpha")


@pytest.mark.parametrize("outcome", ["claim", "unsupported", "abstain", "uncited", "timeout", "over-budget", "drift", "source-replaced"])
def test_metered_reflection_selects_only_the_verified_fact_or_abstains(memories, outcome):
    from ergora.improvement import lessons
    from ergora.improvement.observer_budget import ObserverBudget

    evidence = _lesson_observation(memories, ambiguous=True)
    budget = ObserverBudget.from_task(600, 1000, .2, .1)
    calls = []
    def recheck():
        return {**evidence, "verified": False} if outcome == "source-replaced" and calls else evidence
    def send(request):
        calls.append(request)
        if outcome == "timeout":
            raise TimeoutError("reply lost")
        if outcome == "drift":
            evidence["repo_scope"]["commit"] = "3" * 40
        if outcome == "unsupported":
            return {"tokens": 7, "response": {"evidence_sha256": request["evidence_sha256"], "claim": "Irreparable GPU damage."}}
        return {"tokens": 120 if outcome == "over-budget" else 7,
                "response": {"evidence_sha256": "b" * 64 if outcome == "uncited" else request["evidence_sha256"],
                             "selected_fact": None if outcome == "abstain" else request["signal"]["category"]}}
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: lessons.distill_lessons(memories, evidence, budget=budget, send=send, recheck=recheck), range(2)))
    request, = calls
    assert request["mode"] == "read-only" and request["snapshot"] == evidence["snapshot"]
    assert request["signal"]["source"] == evidence["signals"][0]["source"]
    assert request["response_contract"] == {"evidence_sha256": evidence["evidence_sha256"],
                                            "selected_fact": [evidence["signals"][0]["category"], None]}
    assert 0 < request["timeout_seconds"] <= 120 and request["max_total_tokens"] == 100
    assert sum(row["status"] == "recorded" for row in results) == (outcome == "claim")
    if outcome in {"abstain", "uncited", "unsupported", "timeout", "over-budget"}:
        assert all(row["reason"] == "synthesis-unconfirmed" for row in results)
    if outcome == "claim":
        assert lessons.distill_lessons(memories, evidence, budget=budget, send=send, recheck=recheck)["reason"] == "duplicate"
        assert len(calls) == 1
        assert next(r["card"]["text"] for r in results if "card" in r).endswith("invalid_structured_result occurred under review on linux.")
    if outcome in {"abstain", "uncited", "unsupported"}:
        marker, = memories.root.rglob("lesson-*.json")
        assert json.loads(marker.read_bytes())["tokens"] == 7 and budget.tokens == 93
    assert len(memory.list_active_local(memories, "alpha")) == (outcome == "claim")
    assert lessons.distill_lessons(memories, evidence, recheck=lambda: evidence, send=lambda _: pytest.fail("duplicate dispatch"))["status"] == "no-new-lesson"


def test_recall_charges_exact_utf8_bytes_and_reads_only_local_revisions(memories):
    from datetime import datetime

    from ergora.improvement import lessons

    state = memories
    evidence = _lesson_observation(state)
    doc = lessons.distill_lessons(state, evidence, recheck=lambda: evidence)["card"]
    scope = evidence["repo_scope"]
    def recall(**kwargs):
        return lessons.recall_lessons(state, "alpha", repo_scope=scope, **kwargs)
    first = recall()
    lesson = memory.lesson_from_markdown(doc["text"], doc["source"])
    assert lesson is not None
    statement = lesson["statement"]
    room = 4096 - (len(first["text"].encode()) - len(statement.encode()))
    replacement = "界" * (room // 3) + "x" * (room % 3)
    memory.save(state, "alpha", doc["text"].removesuffix(statement) + replacement, doc["source"], doc["id"], 1)
    exact = recall()
    assert exact["text"].startswith(lessons.HEADER) and exact["text"].endswith(replacement)
    assert len(exact["text"].encode()) == 4096 and exact["handles"][0]["revision"] == 2
    assert recall(max_bytes=4095)["text"] == "" and recall(limit=0)["handles"] == ()
    assert not recall(now=datetime.fromisoformat(doc["expires_at"]))["handles"]
    memory.delete(state, "alpha", doc["id"], 2)
    assert not recall()["text"]


def test_recall_ranks_scope_signature_relevance_and_recency_before_applying_limit(memories):
    from datetime import UTC, datetime, timedelta

    from ergora.improvement import lessons
    from ergora.storage.assets import canonical_sha256

    stamp = datetime.now(UTC)
    scope = _lesson_scope()
    rows = {}
    for name, hours, statement, signature, commit in [
        ("other", 0, "A different observation.", "unused", "1"),
        ("recent", 1, "The parser stalled.", "parse", "1"),
        ("older", 2, "The parser stalled.", "parse", "1"),
        ("relevant", 0, "The parser stalled.", "unused", "1"),
        ("broader", 0, "The parser stalled.", "parse", "2"),
    ]:
        digest = canonical_sha256(name)
        card = {"category": "failure_signature", "error_signature": signature, "evidence_sha256": digest, "run_id": name,
                "terminal_at": (stamp - timedelta(hours=hours)).isoformat(), "statement": statement,
                "repo_scope": {**scope, "commit": commit * 40, "verified_across_commits": commit == "2"}}
        rows[name] = memory.record_lesson_card(memories, "alpha", card, {"uri": f"runs/{name}", "revision": digest})["card"]
    result = lessons.recall_lessons(memories, "alpha", repo_scope=scope, goal="parser stalled", limit=100, now=stamp.isoformat())
    assert [h["sha256"] for h in result["handles"]] == [workflow_support.sha(rows[k]) for k in ("recent", "older", "relevant")]


@pytest.mark.parametrize("ambiguous", [False, True])
def test_distillation_requires_current_source_before_spending_or_saving(memories, ambiguous):
    from ergora.improvement import lessons

    evidence = _lesson_observation(memories, ambiguous=ambiguous)
    def no_send(_):
        pytest.fail("Stale source authorized synthesis")
    for recheck in (None, lambda: _lesson_observation(memories, ambiguous=ambiguous, fencing_epoch=2)):
        assert lessons.distill_lessons(memories, evidence, send=no_send, recheck=recheck) == {"status": "no-new-lesson", "reason": "snapshot-drift"}
    assert not memory.list_active_local(memories, "alpha")
    assert not list(memories.root.rglob("lesson-*.json"))


def test_local_recall_reads_committed_wal_and_leaves_closed_database_untouched(memories, tmp_path):
    from ergora.improvement import lessons

    state = memories
    scope = _lesson_scope()
    def recall():
        return lessons.recall_lessons(state, "alpha", repo_scope=scope)["handles"]
    with state.connect() as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("BEGIN")
        writer.execute("SELECT count(*) FROM memories").fetchone()
        assert not recall()
        evidence = _lesson_observation(state)
        doc = lessons.distill_lessons(state, evidence, recheck=lambda: evidence)["card"]
        assert (state.root / "ergora.sqlite3-wal").stat().st_size > 0
        assert recall()[0]["revision"] == doc["revision"]
        orphaned = tmp_path / "recovered"
        orphaned.mkdir()
        for name in ("ergora.sqlite3", "ergora.sqlite3-wal"):
            (orphaned / name).write_bytes((state.root / name).read_bytes())
    snapshot = set(orphaned.iterdir())
    retained = lessons.recall_lessons(State(orphaned, read_only=True), "alpha", repo_scope=scope)
    assert retained["handles"] == recall()
    assert set(orphaned.iterdir()) == snapshot
    before = set(state.root.iterdir())
    assert not any(p.name.endswith(("-wal", "-shm")) for p in before)
    assert recall()[0]["revision"] == doc["revision"]
    assert set(state.root.iterdir()) == before


def test_recall_crlf_revision_preserves_original_digest_and_requires_exact_commit(memories):
    from ergora.improvement import lessons

    scope = {**_lesson_scope(), "verified_across_commits": True}
    evidence = _lesson_observation(memories, repo_scope=scope)
    doc = lessons.distill_lessons(memories, evidence, recheck=lambda: evidence)["card"]
    assert "verified_across_commits" not in doc["text"]
    _, header, body = doc["text"].split("---\n")
    metadata = json.loads(header)
    metadata["repo_scope"]["verified_across_commits"] = True
    historical = "\ufeff---\r\n" + json.dumps(metadata) + "\r\n---\r\n" + body
    revision = memory.save(memories, "alpha", historical, doc["source"], doc["id"], 1)
    handle, = lessons.recall_lessons(memories, "alpha", repo_scope=scope)["handles"]
    assert handle["revision"] == 2 and handle["sha256"] == workflow_support.sha(revision)
    assert not lessons.recall_lessons(memories, "alpha", repo_scope={**scope, "commit": "2" * 40})["handles"]

def test_ambiguous_synthesis_requires_owner_budget(memories):
    from ergora.improvement import lessons

    evidence = _lesson_observation(memories, ambiguous=True)
    result = lessons.distill_lessons(memories, evidence, recheck=lambda: evidence,
                                     send=lambda _: pytest.fail("Synthesis spent without an owner budget"))
    assert result == {"status": "no-new-lesson", "reason": "synthesis-required"}
    assert not list(memories.root.rglob("lesson-*.json"))
    assert not memory.list_active_local(memories, "alpha")


def test_lesson_insert_rechecks_run_after_waiting_for_a_writer(memories):
    from ergora.improvement import lessons

    evidence = _lesson_observation(memories)
    observed = threading.Event()

    def read():
        observed.set()
        return evidence

    with ThreadPoolExecutor(1) as pool:
        with memories.transaction() as db:
            db.execute("UPDATE autopilot_runs SET fencing_epoch=2 WHERE run_id='original'")
            pending = pool.submit(lessons.distill_lessons, memories, evidence, recheck=read)
            assert observed.wait(timeout=5)
        assert pending.result(timeout=5) == {"status": "no-new-lesson", "reason": "snapshot-drift"}
    assert not memory.list_active_local(memories, "alpha")


def _resolution_signal(scope, head="2" * 64):
    proof = {"head_commit": head, "workspace_artifact_uri": "workspace/ws-writer.md",
             "workspace_artifact_sha256": "a" * 64, "acceptance_command_sha256": "b" * 64, "review_attempt": "review"}
    return {"category": "verified_resolution", "base_commit": scope["commit"], "head_commit": head,
            "review_attempt": "review", "resolution_proof": proof, "diagnosis": "Workers hung", "resolution": "Abort verified",
            "source": {"uri": "runs/review/result.json", "revision": "c" * 64}}


def test_verified_resolution_preserves_review_source_in_shared_recall(memories, tmp_path):
    import hashlib

    from ergora.improvement import lessons, shared_cases

    scope = {**_lesson_scope(), "commit": "1" * 64}
    signal = _resolution_signal(scope)
    evidence = _lesson_observation(memories, terminal_status="completed", repo_scope=scope, signals=[signal])
    with memories.transaction() as db:
        db.execute("UPDATE autopilot_runs SET status='completed' WHERE run_id='original'")
    card = lessons.distill_lessons(memories, evidence, recheck=lambda: evidence)["card"]
    decoded = memory.lesson_from_markdown(card["text"], card["source"])
    assert decoded and decoded["resolution_proof"] == signal["resolution_proof"]
    assert scope["commit"] in decoded["statement"] and signal["head_commit"] in decoded["statement"]
    draft = tmp_path / "resolution.md"
    draft.write_text(shared_cases.lesson_draft(card), encoding="utf-8")
    library = tmp_path / "library"
    library.mkdir()
    digest = hashlib.sha256(draft.read_bytes()).hexdigest()
    record = shared_cases.publish(library, draft, expected_revision=0, sha256=digest)["record"]
    assert record["sources"] == [signal["source"]]
    shared, = shared_cases.applicable_lesson_cards(library, scope, memory.observation_time(None))
    assert shared[0] == decoded
    revision = shared_cases.lesson_draft(card, revision=2)
    for replacement in ("f"*64, "invalid"):
        draft.write_text(revision.replace("a"*64, replacement), encoding="utf-8")
        with pytest.raises(ValueError, match="original workspace evidence"):
            shared_cases.publish(library, draft, expected_revision=1, sha256=hashlib.sha256(draft.read_bytes()).hexdigest())
    memory.delete(memories, "alpha", card["id"], card["revision"])
    recalled = lessons.recall_lessons(memories, "alpha", repo_scope={**scope, "shared_library": str(library)})
    handle, = recalled["handles"]
    assert handle["uri"] == f"shared-case://{card['id']}/1" and handle["category"] == "verified_resolution"
    withdrawn = revision.removesuffix(card["text"]).replace('"status": "verified"', '"status": "withdrawn"')
    draft.write_text(withdrawn + "Retired.", encoding="utf-8")
    shared_cases.publish(library, draft, expected_revision=1, sha256=hashlib.sha256(draft.read_bytes()).hexdigest())
    draft.write_text(shared_cases.lesson_draft(card, revision=3), encoding="utf-8")
    shared_cases.publish(library, draft, expected_revision=2, sha256=hashlib.sha256(draft.read_bytes()).hexdigest())
    restored, = shared_cases.applicable_lesson_cards(library, scope, memory.observation_time(None))
    assert restored[0] == decoded


@pytest.mark.parametrize(("status", "head"), [("failed", "2" * 40), ("completed", "1" * 40), ("completed", "2" * 7)])
def test_resolution_requires_completed_change(memories, status, head):
    from ergora.improvement import lessons

    signal = _resolution_signal(_lesson_scope(), head)
    evidence = _lesson_observation(memories, terminal_status=status, signals=[signal])
    assert lessons.select_lesson_signal(evidence) == {"status": "no-new-lesson", "reason": "no-eligible-signal"}


def _record_resolution(state):
    from ergora.improvement import lessons

    signal = _resolution_signal(_lesson_scope())
    evidence = _lesson_observation(state, terminal_status="completed", signals=[signal])
    return lessons.distill_lessons(state, evidence, recheck=lambda: evidence)["card"]


def test_resolution_without_host_proof_is_not_recalled(memories, tmp_path):
    import hashlib

    from ergora.improvement import lessons, shared_cases

    doc = _record_resolution(memories)
    draft = shared_cases.lesson_draft(doc).removesuffix(doc["text"])
    _, header, body = doc["text"].split("---\n")
    metadata = json.loads(header)
    del metadata["resolution_proof"]
    historical = "---\n" + json.dumps(metadata) + "\n---\n" + body
    assert memory.lesson_from_markdown(historical, doc["source"]) is None
    doc["text"] = historical
    with memories.transaction() as db:
        db.execute("UPDATE memories SET document=? WHERE project='alpha' AND id=?", (json.dumps(doc), doc["id"]))
    assert memory.list_active_local(memories, "alpha") == [doc]
    assert not lessons.recall_lessons(memories, "alpha", repo_scope=_lesson_scope())["handles"]
    library = tmp_path / "library"
    library.mkdir()
    path = tmp_path / "legacy.md"
    path.write_text(draft + historical, encoding="utf-8")
    shared_cases.publish(library, path, expected_revision=0, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    assert not list(shared_cases.applicable_lesson_cards(library, _lesson_scope(), memory.observation_time(None)))
    scope = {**_lesson_scope(), "shared_library": str(library)}
    assert not lessons.recall_lessons(memories, "alpha", repo_scope=scope)["handles"]


@pytest.mark.parametrize(("key", "value"), [
    ("head_commit", "2"*12), ("head_commit", "1"*40), ("workspace_artifact_uri", "runs/report"),
    ("workspace_artifact_sha256", "x"*64), ("acceptance_command_sha256", "a"*63),
    ("review_attempt", "different"), ("review_attempt", "../review"), ("extra", True),
])
def test_resolution_rejects_inconsistent_provenance(memories, key, value):
    from ergora.improvement import lessons

    doc = _record_resolution(memories)
    _, header, body = doc["text"].split("---\n")
    metadata = json.loads(header)
    metadata["resolution_proof"][key] = value
    assert memory.lesson_from_markdown("---\n" + json.dumps(metadata) + "\n---\n" + body, doc["source"]) is None
    signal = _resolution_signal(_lesson_scope())
    signal["resolution_proof"][key] = value
    evidence = _lesson_observation(memories, terminal_status="completed", signals=[signal])
    assert lessons.select_lesson_signal(evidence)["reason"] == "no-eligible-signal"


def test_resolution_correction_preserves_original_proof(memories):
    from ergora.improvement import lessons

    doc = _record_resolution(memories)
    changed = doc["text"].replace("a"*64, "f"*64)
    assert changed != doc["text"]
    with pytest.raises(ValueError, match="original workspace evidence"):
        memory.save(memories, "alpha", changed, doc["source"], doc["id"], 1)
    corrected = doc["text"].replace("Workers hung", "Workers stalled")
    memory.save(memories, "alpha", corrected, doc["source"], doc["id"], 1)
    assert "Workers stalled" in lessons.recall_lessons(memories, "alpha", repo_scope=_lesson_scope())["text"]
    signal = {**_resolution_signal(_lesson_scope()), "base_commit": "3"*40}
    evidence = _lesson_observation(memories, terminal_status="completed", signals=[signal])
    assert lessons.select_lesson_signal(evidence)["reason"] == "no-eligible-signal"


def test_expired_insert_does_not_create_a_revision(memories):
    doc = _record_resolution(memories)
    card = memory.lesson_from_markdown(doc["text"], doc["source"])
    assert card
    outcome = memory.record_lesson_card(memories, "alpha", {**card, "run_id": "expired"}, doc["source"],
                                        expires_at="2000-01-01T00:00:00Z")
    assert outcome == {"status": "expired"}
    assert memory.list_active_local(memories, "alpha") == [doc]
