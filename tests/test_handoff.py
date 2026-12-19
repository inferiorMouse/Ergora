"""Portable packets prove bytes and declared links, without an execution service."""

import hashlib
import json
import os
import stat
import subprocess
import sys
import zipfile
from copy import deepcopy
from pathlib import Path

import pytest
from fixtures.agents_support import create_agent_project
from fixtures.workflow_support import canonical, sha, text_evidence

import ergora.evidence.handoff as handoff
import ergora.interfaces.cli as cli
from ergora.autopilot import handoff as autopilot_handoff
from ergora.autopilot.exports import _handoff_evidence
from ergora.autopilot.policy import experiment_cards


@pytest.mark.parametrize("handoff_id", ["ho-0123456789ab", "handoff-0123456789ab"])
def test_autopilot_handoff_summary_bounded_metadata(tmp_path, handoff_id):
    assert autopilot_handoff.summarize_handoffs(tmp_path) == {
        "handoffs": [], "evidence": [], "attestation_count": 0, "truncated": False,
    }
    directory = tmp_path / "handoffs"
    directory.mkdir()
    timestamp = "2026-01-01T10:00:00Z"
    handoff_record = {
        "kind": "autopilot-execution-handoff", "handoff_kind": "training-experiment", "handoff_id": handoff_id,
        "created_at": timestamp, "handoff_sha256": "a" * 64, "receipts_sha256": "b" * 64,
        "leaf_receipts": [{"path": "unavailable-result.json"}],
    }
    evidence_record = {
        "kind": "autopilot-execution-evidence", "handoff_kind": "training-experiment", "handoff_id": handoff_id,
        "evidence_id": "abcdef012345", "recorded_at": timestamp, "evidence_sha256": "c" * 64,
        "operator_attestation": {"correctness_passed": False}, "evidence_files": [{"path": "unavailable.log"}],
    }
    (directory / f"{handoff_id}.json").write_text(json.dumps(handoff_record), encoding="utf-8")
    (directory / "evidence-abcdef012345.json").write_text(json.dumps(evidence_record), encoding="utf-8")
    assert autopilot_handoff.summarize_handoffs(tmp_path) == {
        "handoffs": [{
            "handoff_id": handoff_id, "kind": "training-experiment", "exported_at": timestamp,
            "digest_present": True, "integrity_present": True,
        }],
        "evidence": [{
            "handoff_id": handoff_id, "kind": "training-experiment", "evidence_id": "abcdef012345",
            "recorded_at": timestamp, "attestation_count": 1, "digest_present": True, "integrity_present": False,
        }],
        "attestation_count": 1, "truncated": False,
    }
    limited = autopilot_handoff.summarize_handoffs(tmp_path, max_items=1)
    assert len(limited["handoffs"]) + len(limited["evidence"]) == 1
    assert limited["truncated"] is True
    (directory / "handoff-oversized.json").write_bytes(b"x" * (128 * 1024 + 1))
    (directory / "handoff-malformed.json").write_text("{", encoding="utf-8")
    partial = autopilot_handoff.summarize_handoffs(tmp_path)
    assert len(partial["handoffs"]) == len(partial["evidence"]) == 1
    assert partial["truncated"] is True


@pytest.mark.parametrize("digest", ["packet_sha256", "next_input_sha256", "evidence_sha256"])
def test_autopilot_handoff_digest_failure_is_an_offline_verification_result(tmp_path, monkeypatch, capsys, digest):
    state, repo = create_agent_project(tmp_path)
    run_id, handoff_id = "a" * 16, "ho-example"
    (state.root / "autopilot" / "runs" / run_id / "handoffs").mkdir(parents=True)
    recorded = {"project": "demo", "run_id": run_id, "handoff_id": handoff_id,
                "handoff_kind": "training-experiment", "handoff_sha256": "b" * 64}
    monkeypatch.setattr(autopilot_handoff, "inspect_handoff", lambda *_: recorded)
    evidence_file = repo / "observation.txt"
    evidence_file.write_text("measured", encoding="utf-8")
    packet = autopilot_handoff.attach_execution_evidence(
        state, run_id, handoff_id, autopilot_handoff.EvidenceSubmission([evidence_file], correctness_passed=True),
    )
    path = Path(packet["path"])
    document = json.loads(path.read_bytes())
    if digest == "next_input_sha256":
        document[digest] = sha(document["next_round_inputs"])
        document["packet_sha256"] = sha({k: v for k, v in document.items() if k != "packet_sha256"})
        path.write_bytes(canonical(document))
    assert autopilot_handoff.verify_evidence_packet(path)["verified"] is True

    document[digest] = "0" * 64
    if digest != "packet_sha256":
        document["packet_sha256"] = sha({k: v for k, v in document.items() if k != "packet_sha256"})
    path.write_bytes(canonical(document))
    monkeypatch.setattr(_handoff_evidence, "_verify_referenced_evidence_file", lambda _: pytest.fail("Read unverified file"))
    home = tmp_path / "offline-home"
    command = ["--home", str(home), "run", "handoff", "verify", str(path)]
    assert cli.main([*command, "--format", "json"]) == 1
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert not output.err
    assert result["status"] == "failed" and result["verified"] is False and result["packet_digest_verified"] is False
    assert result["evidence_id"] == packet["evidence_id"]
    assert result["file_count"] == 1 and result["verified_files"] == 0 and result["files"] == []
    assert digest in result["errors"][0]
    assert cli.main([*command, "--format", "human"]) == 1
    human = capsys.readouterr()
    assert "failed (0/1 files verified)" in human.out and digest in human.out
    assert not human.err and not home.exists()


@pytest.fixture
def experiment_card_document():
    return {
        "experiment_cards": [{
            "id": "fused-optimizer", "baseline_ref": "commit:0123456789abcdef",
            "candidate_delta": "Fuse the optimizer update.\n```", "resource_budget": {"gpu_hours": 2.5, "max_steps": 120},
            "falsification_condition": "Stop if steady-state step time exceeds 420 ms", "status": "falsified",
        }],
        "falsified_constraints": [{
            "card_id": "fused-optimizer", "observed_metric": {"step_ms": 428.25},
            "window": "steps 41–80", "stop_reason": "Step time exceeded threshold", "hardware_bound": "memory bandwidth",
        }],
    }


def test_experiment_cards_round_trip(experiment_card_document):
    document = experiment_card_document
    encoded = experiment_cards.format_experiment_cards(document)
    markdown = experiment_cards.format_experiment_cards(document, output_format="markdown")
    assert json.loads(encoded) == document
    assert markdown == f"```json\n{encoded}```\n"
    assert experiment_cards.parse_experiment_cards(markdown) == document
    replayed = experiment_cards.parse_experiment_cards(encoded)
    assert replayed == document
    replayed["experiment_cards"][0]["resource_budget"]["gpu_hours"] = 4
    assert document["experiment_cards"][0]["resource_budget"]["gpu_hours"] == 2.5
    duplicate_key = encoded.replace('"id": ', '"id": "duplicate", "id": ')
    with pytest.raises(ValueError, match="Duplicate field"):
        experiment_cards.parse_experiment_cards(duplicate_key)


@pytest.mark.parametrize(("table", "field", "value", "error"), [
    ("experiment_cards", "command", "launch training", "requires exactly"),
    ("experiment_cards", "id", "spaces in id", "short identifier"),
    ("experiment_cards", "baseline_ref", "", "nonempty text"),
    ("experiment_cards", "candidate_delta", "x" * 513, "nonempty text"),
    ("experiment_cards", "resource_budget", {"gpu_hours": -1}, "finite number"),
    ("experiment_cards", "resource_budget", {"gpu_hours": True}, "finite number"),
    ("falsified_constraints", "observed_metric", {"step_ms": float("inf")}, "finite number"),
    ("falsified_constraints", "card_id", "unknown", "must reference"),
    ("falsified_constraints", "hardware_bound", [], "nonempty text"),
])
def test_experiment_cards_reject_invalid_fields(experiment_card_document, table, field, value, error):
    experiment_card_document[table][0][field] = value
    with pytest.raises(ValueError, match=error):
        experiment_cards.format_experiment_cards(experiment_card_document)
    with pytest.raises(ValueError, match=error):
        experiment_cards.parse_experiment_cards(json.dumps(experiment_card_document))


def collect(evidence, tmp_path):
    index, binary = evidence
    path = tmp_path / 'handoff.zip'
    result = handoff.create(index, lambda artifact: binary, path)
    return path, result


def rewrite(path, change):
    with zipfile.ZipFile(path) as archive:
        members = [(entry, archive.read(entry)) for entry in archive.infolist()]
    members = change(members)
    with zipfile.ZipFile(path, 'w') as archive:
        for entry, raw in members:
            archive.writestr(entry, raw)


def change_manifest(path, change):
    def update(members):
        result = []
        for entry, raw in members:
            if entry.filename == 'manifest.json':
                manifest = json.loads(raw)
                change(manifest)
                raw = canonical(manifest)
            result.append((entry, raw))
        return result
    rewrite(path, update)


@pytest.mark.parametrize('outcome', ['normal', 'cancelled', 'failed', 'optional-checks'])
def test_roundtrip_preserves_bytes_original_result_and_limited_proof(evidence, tmp_path, outcome):
    index, binary = evidence
    if outcome == 'cancelled':
        index['original_outcome']['status'] = 'CANCEL_UNCONFIRMED'
    elif outcome == 'failed':
        index.update(temporal_status='FAILED', original_outcome=None)
        index['jobs'][0]['outcome_reference_state'] = 'not_recorded'
    elif outcome == 'optional-checks':
        receipt = index['jobs'][0]['receipt']
        receipt.pop('checks')
        index['jobs'][0]['receipt_sha256'] = sha(receipt)
        index['original_outcome']['verification'] = deepcopy(receipt)
    index['original_outcome_sha256'] = sha(index['original_outcome']) if index['original_outcome'] else None
    before = deepcopy(index)
    reads = []
    path = tmp_path / 'handoff.zip'
    result = handoff.create(index, lambda artifact: (reads.append(artifact) or binary), path)
    verified = handoff.verify(path, sha256=result['sha256'])
    assert index == before and len(reads) == 1
    assert verified['status'] == 'verified' and verified['external_sha256'] == 'matches'
    assert verified['execution_success'] is None and verified['origin_authenticated'] is False
    assert verified['original_outcome'] == index['original_outcome']
    assert verified['artifacts'] == 1 and verified['artifact_bytes'] == len(binary)
    assert verified['sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()
    with zipfile.ZipFile(path) as archive:
        assert set(archive.namelist()) == {'manifest.json', 'blobs/' + hashlib.sha256(binary).hexdigest()}
        manifest = json.loads(archive.read('manifest.json'))
        assert manifest['index'] == index and manifest['index_sha256'] == sha(index)
        assert archive.read('blobs/' + hashlib.sha256(binary).hexdigest()) == binary
    selected = handoff.evidence(path, sha256=result['sha256'])
    assert selected['index'] == index and selected['artifacts'] == []
    assert selected['execution_success'] is None and selected['origin_authenticated'] is False


def test_selected_text_keeps_exact_job_receipt_full_body_and_negative_evidence(evidence, tmp_path, monkeypatch, capsys):
    texts = ['完整负结果与原成本未知。\n' * 800, 'Distinct job, same artifact name.\n']
    index, blobs = text_evidence(evidence, texts)
    path = tmp_path / 'text.zip'
    collected = handoff.create(index, lambda artifact: blobs[artifact['sha256']], path)
    selection = [{'job_id': 'job-2', 'name': 'record'}, {'job_id': 'job-1', 'name': 'record'}]
    response = handoff.evidence(path, selection, sha256=collected['sha256'])
    assert response['index'] == index and response['index']['usage']['cost']['state'] == 'not_recorded'
    assert response['execution_success'] is None and response['origin_authenticated'] is False
    assert response['packet_sha256'] == collected['sha256'] and response['index_sha256'] == sha(index)
    assert response['sha256'] == sha({key: value for key, value in response.items() if key != 'sha256'})
    for selected, number in zip(response['artifacts'], (2, 1), strict=True):
        job = index['jobs'][number - 1]
        assert selected['job_id'] == job['job_id'] and selected['job_sha256'] == job['job_sha256']
        assert selected['receipt_sha256'] == job['receipt_sha256']
        assert selected['artifact'] == job['receipt']['artifacts'][0]
        assert selected['text'] == texts[number - 1] and selected['bytes'] == len(texts[number - 1].encode())
    selected_file = tmp_path / 'selection.json'
    selected_file.write_text(json.dumps(selection))
    def forbidden(*args, **kwargs):
        raise AssertionError('Offline evidence reading cannot initialize State')
    monkeypatch.setattr(cli, 'State', forbidden)
    root = tmp_path / 'unused-state'
    assert cli.main(['--home', str(root), 'workflow', 'plumbing', 'handoff', 'read', str(path), '--selection', str(selected_file),
                     '--sha256', collected['sha256']]) == 0
    assert json.loads(capsys.readouterr().out) == response and not root.exists()


def test_evidence_reader_uses_verified_bytes_when_original_path_changes(evidence, tmp_path, monkeypatch):
    index, blobs = text_evidence(evidence, ['Original complete evidence.'])
    path = tmp_path / 'text.zip'
    collected = handoff.create(index, lambda artifact: blobs[artifact['sha256']], path)
    original = handoff._verified_packet
    def replace_after_verification(*args, **kwargs):
        packet = original(*args, **kwargs)
        path.write_bytes(b'Replaced after the verified read')
        return packet
    monkeypatch.setattr(handoff, '_verified_packet', replace_after_verification)
    response = handoff.evidence(path, [{'job_id': 'job-1', 'name': 'record'}], sha256=collected['sha256'])
    assert response['artifacts'][0]['text'] == 'Original complete evidence.'
    assert response['packet_sha256'] == collected['sha256']
    assert hashlib.sha256(path.read_bytes()).hexdigest() != response['packet_sha256']


def test_aliases_cannot_amplify_text_before_the_selection_size_check(evidence, tmp_path, monkeypatch):
    body = 'Complete source bytes. ' * 14000
    index, blobs = text_evidence(evidence, [body])
    job = index['jobs'][0]
    artifact = job['receipt']['artifacts'][0]
    job['receipt']['artifacts'] = [{**artifact, 'name': f'record-{number}'} for number in range(32)]
    job['receipt']['checks'][0]['artifact'] = 'record-0'
    job['receipt_sha256'] = sha(job['receipt'])
    path = tmp_path / 'aliases.zip'
    handoff.create(index, lambda item: blobs[item['sha256']], path)
    original = handoff.zipfile.ZipFile.read
    reads = []
    allowance = handoff.MANIFEST_LIMIT // len(body.encode())
    def bounded_read(archive, name, *args, **kwargs):
        filename = name.filename if isinstance(name, zipfile.ZipInfo) else name
        if filename.startswith('blobs/'):
            reads.append(filename)
            # One full verifier read, followed only by bodies within the budget.
            if len(reads) > 1 + allowance:
                raise AssertionError('Over-budget alias body was read before rejection')
        return original(archive, name, *args, **kwargs)
    monkeypatch.setattr(handoff.zipfile.ZipFile, 'read', bounded_read)
    with pytest.raises(ValueError, match='Complete handoff selection exceeds'):
        handoff.evidence(path, [{'job_id': job['job_id'], 'name': item['name']} for item in job['receipt']['artifacts']])
    assert len(reads) <= 1 + allowance


@pytest.mark.parametrize('body', [b'\xff\x80', b'embedded\0text', '完整资料' * 100_000])
def test_unreadable_or_over_capacity_evidence_does_not_emit_partial_output(evidence, tmp_path, body, capsys):
    index, blobs = text_evidence(evidence, ['First complete artifact.', body])
    path = tmp_path / 'text.zip'
    handoff.create(index, lambda artifact: blobs[artifact['sha256']], path)
    selected_file = tmp_path / 'selection.json'
    selected_file.write_text(json.dumps([{'job_id': f'job-{number}', 'name': 'record'} for number in (1, 2)]))
    assert cli.main(['workflow', 'plumbing', 'handoff', 'read', str(path), '--selection', str(selected_file)]) == 2
    captured = capsys.readouterr()
    assert captured.out == '' and 'handoff' in captured.err.lower()


@pytest.mark.parametrize('change', ['incomplete', 'contract', 'request', 'outcome', 'receipt', 'history',
                                  'reference', 'duplicate-job', 'unsafe-path', 'check'])
def test_inconsistent_declared_links_cannot_be_collected(evidence, tmp_path, change):
    index, binary = evidence
    if change == 'incomplete':
        index['published_evidence'] = 'incomplete'
    elif change == 'contract':
        index['contract']['spec']['profile']['limits']['max_parallel_units'] = 3
    elif change == 'request':
        index['request_sha256'] = 'e' * 64
    elif change == 'outcome':
        index['original_outcome']['task_id'] = 'other-task'
    elif change == 'receipt':
        index['jobs'][0]['receipt']['candidate_sha'] = 'e' * 40
    elif change == 'history':
        index['history_jobs_sha256'] = 'e' * 64
    elif change == 'reference':
        index['jobs'][0]['outcome_reference_state'] = 'not_recorded'
    elif change == 'duplicate-job':
        index['jobs'].append(deepcopy(index['jobs'][0]))
    else:
        receipt = index['jobs'][0]['receipt']
        if change == 'unsafe-path':
            receipt['artifacts'][0]['path'] = '../outside'
        else:
            receipt['checks'][0]['artifact'] = 'missing'
        index['jobs'][0]['receipt_sha256'] = sha(receipt)
        index['jobs'][0]['outcome_reference_state'] = 'differs'
    with pytest.raises(ValueError):
        handoff.create(index, lambda artifact: binary, tmp_path / 'bad.zip')
    assert list(tmp_path.iterdir()) == []


def test_create_only_publication_and_failure_cleanup(evidence, tmp_path):
    index, binary = evidence
    destination = tmp_path / 'existing.zip'
    destination.write_bytes(b'original')
    with pytest.raises(ValueError, match='existing destinations'):
        handoff.create(index, lambda artifact: binary, destination)
    assert destination.read_bytes() == b'original'
    destination.unlink()
    with pytest.raises(ValueError, match='artifact bytes'):
        handoff.create(index, lambda artifact: b'changed', destination)
    assert list(tmp_path.iterdir()) == []

    def racing_reader(artifact):
        destination.write_bytes(b'concurrent file')
        return binary
    with pytest.raises(FileExistsError):
        handoff.create(index, racing_reader, destination)
    assert destination.read_bytes() == b'concurrent file' and list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize('changed', ['stage', 'job_id', 'job_sha256', 'receipt_sha256'])
def test_parallel_review_receipts_keep_their_own_original_outcome_references(evidence, tmp_path, changed):
    index, binary = evidence
    aggregate = {'schema_version': 2, 'kind': 'composition-review-aggregate', 'decision': 'approve',
                 'candidate_sha': 'a' * 40, 'admission_sha256': 'e' * 64, 'review_instance': 'root', 'members': {}}
    for number, path in enumerate(('root/structure/review', 'root/correctness/review'), 2):
        job = deepcopy(index['jobs'][0])
        receipt = job['receipt']
        job.update(job_id='job-' + str(number), job_sha256=str(number) * 64, stage='review:' + path)
        receipt.update(job_id=job['job_id'], job_sha256=job['job_sha256'])
        receipt['actor'].update(kind='agent', role='reviewer', session_id='review-' + str(number))
        job['receipt_sha256'] = sha(receipt)
        index['jobs'].append(job)
        aggregate['members'][path] = {'stage': job['stage'], 'job_id': job['job_id'],
            'job_sha256': job['job_sha256'], 'receipt_sha256': job['receipt_sha256'],
            'review_requirement': 'required', 'decision': 'approve'}
    index['original_outcome']['review'] = aggregate
    index['original_outcome_sha256'] = sha(index['original_outcome'])
    index['history_jobs_sha256'] = sha([{'job_id': job['job_id'], 'job_sha256': job['job_sha256']}
                                       for job in sorted(index['jobs'], key=lambda item: item['job_id'])])
    result = handoff.create(index, lambda artifact: binary, tmp_path / 'parallel.zip')
    assert handoff.verify(tmp_path / 'parallel.zip', sha256=result['sha256'])['original_outcome']['review'] == aggregate
    aggregate['members']['root/structure/review'][changed] = 'f' * 64
    index['original_outcome_sha256'] = sha(index['original_outcome'])
    with pytest.raises(ValueError, match='outcome receipt reference'):
        handoff.create(index, lambda artifact: binary, tmp_path / 'changed.zip')


@pytest.mark.parametrize('kind', ['bytes', 'missing', 'extra', 'duplicate', 'compression', 'symlink', 'directory'])
def test_archive_mutations_fail_without_extracting(evidence, tmp_path, kind):
    path, _ = collect(evidence, tmp_path)
    def mutate(members):
        entry, raw = members[0]
        if kind == 'bytes':
            members[0] = (entry, b'corrupt')
        elif kind == 'missing':
            members.pop(0)
        elif kind == 'extra':
            members.append((zipfile.ZipInfo('../outside'), b'never extract'))
        elif kind == 'duplicate':
            members.append(members[0])
        elif kind == 'compression':
            entry.compress_type = zipfile.ZIP_DEFLATED
        elif kind == 'symlink':
            entry.external_attr = (stat.S_IFLNK | 0o777) << 16
        elif kind == 'directory':
            members.append((zipfile.ZipInfo('directory/'), b''))
        return members
    if kind == 'duplicate':
        with pytest.warns(UserWarning, match='Duplicate name'):
            rewrite(path, mutate)
    else:
        rewrite(path, mutate)
    with pytest.raises(ValueError):
        handoff.verify(path)
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize('kind', ['index-sha', 'blob-size', 'json-keys', 'identity'])
def test_manifest_mutations_are_checked_in_addition_to_archive_crc(evidence, tmp_path, kind):
    path, _ = collect(evidence, tmp_path)
    if kind == 'json-keys':
        rewrite(path, lambda members: [(entry, raw.replace(b'"schema_version":1', b'"schema_version":1,"schema_version":1', 1)
                                      if entry.filename == 'manifest.json' else raw) for entry, raw in members])
    else:
        def mutate(manifest):
            if kind == 'index-sha':
                manifest['index_sha256'] = 'e' * 64
            elif kind == 'blob-size':
                next(iter(manifest['blobs'].values()))['bytes'] += 1
            else:
                manifest['index']['profile_sha256'] = 'e' * 64
                manifest['index_sha256'] = sha(manifest['index'])
        change_manifest(path, mutate)
    with pytest.raises(ValueError):
        handoff.verify(path)


@pytest.mark.parametrize('kind', ['check-id', 'job-id', 'job-digest', 'candidate', 'completed-null', 'failed-outcome'])
def test_self_consistent_hashes_do_not_validate_malformed_receipts_or_terminal_claims(evidence, tmp_path, kind):
    path, _ = collect(evidence, tmp_path)
    def mutate(manifest):
        index = manifest['index']
        job = index['jobs'][0]
        receipt = job['receipt']
        if kind == 'check-id':
            receipt['checks'][0]['id'] = ' \n'
        elif kind == 'job-id':
            job['job_id'] += '\n'
            receipt['job_id'] = job['job_id']
        elif kind == 'job-digest':
            job['job_sha256'] += '\n'
            receipt['job_sha256'] = job['job_sha256']
        elif kind == 'candidate':
            receipt['candidate_sha'] += '\n'
        elif kind == 'completed-null':
            index['original_outcome'] = None
            job['outcome_reference_state'] = 'not_recorded'
        else:
            index['temporal_status'] = 'FAILED'
        job['receipt_sha256'] = sha(receipt)
        if index['original_outcome'] is not None:
            index['original_outcome']['verification'] = deepcopy(receipt)
            index['original_outcome_sha256'] = sha(index['original_outcome'])
        else:
            index['original_outcome_sha256'] = None
        index['history_jobs_sha256'] = sha([{'job_id': row['job_id'], 'job_sha256': row['job_sha256']}
                                          for row in sorted(index['jobs'], key=lambda row: row['job_id'])])
        manifest['index_sha256'] = sha(index)
    change_manifest(path, mutate)
    with pytest.raises(ValueError, match='Handoff manifest'):
        handoff.verify(path)


@pytest.mark.parametrize('limit', ['MANIFEST_LIMIT', 'BLOB_LIMIT', 'PAYLOAD_LIMIT', 'PACKET_LIMIT', 'MEMBER_LIMIT'])
def test_verifier_enforces_each_resource_boundary(evidence, tmp_path, monkeypatch, limit):
    path, _ = collect(evidence, tmp_path)
    monkeypatch.setattr(handoff, limit, 1)
    with pytest.raises(ValueError):
        handoff.verify(path)


@pytest.mark.parametrize('limit', ['MANIFEST_LIMIT', 'BLOB_LIMIT', 'PAYLOAD_LIMIT', 'PACKET_LIMIT', 'MEMBER_LIMIT'])
def test_collector_enforces_limits_without_partial_publication(evidence, tmp_path, monkeypatch, limit):
    monkeypatch.setattr(handoff, limit, 1)
    with pytest.raises(ValueError):
        collect(evidence, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_offline_cli_never_initializes_control_state(evidence, tmp_path, monkeypatch, capsys):
    path, result = collect(evidence, tmp_path)
    root = tmp_path / 'unused-control-state'
    def forbidden(*args, **kwargs):
        raise AssertionError('Offline handoff verification cannot initialize State')
    monkeypatch.setattr(cli, 'State', forbidden)
    assert cli.main(['--home', str(root), 'workflow', 'plumbing', 'handoff', 'verify', str(path), '--sha256', result['sha256']]) == 0
    assert json.loads(capsys.readouterr().out)['execution_success'] is None
    assert not root.exists()
    assert cli.main(['--home', str(root), 'workflow', 'plumbing', 'handoff', 'verify', str(path), '--sha256', '0' * 64]) == 2
    assert 'external expected SHA256' in capsys.readouterr().err
    assert cli.main(['workflow', 'plumbing', 'handoff', 'verify', str(path), '--sha256', 'invalid']) == 2
    assert '64 lowercase hex' in capsys.readouterr().err
    assert not root.exists()


def test_native_collector_does_not_load_control_environment_schema_dependencies(evidence, tmp_path):
    index, binary = evidence
    path = tmp_path / 'native.zip'
    code = '''
import importlib.abc, json, sys
from pathlib import Path
class NoControlDependencies(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in ('jsonschema', 'rpds'):
            raise ImportError('Control dependencies are unavailable in this native interpreter')
sys.meta_path.insert(0, NoControlDependencies())
import ergora.evidence.handoff as handoff
data = json.load(sys.stdin)
result = handoff.create(data['index'], lambda artifact: bytes.fromhex(data['bytes']), Path(sys.argv[1]))
assert 'jsonschema' not in sys.modules and 'rpds' not in sys.modules
print(json.dumps(result))
'''
    result = subprocess.run([sys.executable, '-c', code, str(path)],
                            input=json.dumps({'index': index, 'bytes': binary.hex()}), capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    exported = json.loads(result.stdout)
    assert handoff.verify(path, sha256=exported['sha256'])['artifact_bytes'] == len(binary)


def test_non_archive_and_directory_are_rejected(tmp_path):
    path = tmp_path / 'not-a-zip'
    path.write_bytes(b'no archive')
    with pytest.raises(ValueError, match='Invalid handoff packet'):
        handoff.verify(path)
    with pytest.raises(ValueError, match='regular file'):
        handoff.verify(tmp_path)


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux link/FIFO input boundary')
def test_links_and_fifo_are_rejected_before_opening(evidence, tmp_path, monkeypatch):
    path, _ = collect(evidence, tmp_path)
    link = tmp_path / 'link.zip'
    link.symlink_to(path)
    fifo = tmp_path / 'pipe'
    os.mkfifo(fifo)
    def forbidden(*args, **kwargs):
        raise AssertionError('Do not open a link or block on a FIFO')
    monkeypatch.setattr(handoff.os, 'open', forbidden)
    for selected in (link, fifo):
        with pytest.raises(ValueError, match='regular file'):
            handoff.verify(selected)
