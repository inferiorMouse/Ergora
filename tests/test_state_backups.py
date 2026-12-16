"""Offline snapshots bind an unchanged database to the original local file assets."""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import pytest
from fixtures.registrations_support import design_policy

import ergora.configuration.projects as projects
import ergora.configuration.registration_files as native_registration
import ergora.configuration.registrations as registrations
import ergora.definitions.skills as skill_assets
import ergora.improvement.memory as memory
import ergora.operations.backups as backups
from ergora.configuration import validation as contracts
from ergora.storage.state import APPLICATION_ID, SCHEMA_VERSION, State, peek_header_ids


@pytest.fixture
def archive_state(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    state = State(tmp_path / "data")
    projects.create(state, "demo", repo)
    memory.save(state, "demo", "Persistent observation", {"uri": "manual:note", "revision": "one"},
                expires_at="2001-01-01T00:00:00Z")
    source = tmp_path / "demo-skill"
    source.mkdir()
    (source / "SKILL.md").write_text("---\nname: demo-skill\ndescription: Test fixture\n---\nKeep evidence.\n", encoding="utf-8")
    (source / "run.py").write_bytes(b"print('fixture')\n")
    if os.name != "nt":
        (source / "run.py").chmod(0o755)
    bundle = skill_assets.import_bundle(state, "demo", source)
    raw = b"Synthetic source snapshot\n"
    digest = hashlib.sha256(raw).hexdigest()
    path = state.root / "sources/demo" / f"{digest}.raw"
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    (state.root / "empty directory").mkdir()
    (state.root / "额外 文件.txt").write_text("preserve unknown ordinary files\n", encoding="utf-8")
    with state.connect() as db:
        db.execute("INSERT INTO source_snapshots VALUES (?,?,?,?)", ("demo", "https://example.invalid/source", digest, "{}"))
    return state, bundle, path


def test_full_roundtrip_preserves_canonical_rows_skills_sources_unknown_files_and_empty_dirs(archive_state, tmp_path):
    state, skill, raw = archive_state
    contracts.StrictValidator.check_schema(contracts.STATE_BACKUP)
    with state.connect() as db:
        before = [tuple(row) for row in db.execute("SELECT * FROM memories")]
        original_skill = db.execute("SELECT document FROM skill_versions").fetchone()[0]
    result = backups.create(state.root, tmp_path / "snapshot", offline=True)
    assert result["status"] == "backed_up" and result["skills"] == result["source_snapshots"] == 1
    assert result["database_schema_version"] == SCHEMA_VERSION
    assert backups.verify(tmp_path / "snapshot")["manifest_sha256"] == result["manifest_sha256"]
    state.root.rename(tmp_path / "kept-original")
    restored = backups.restore(state.root, tmp_path / "snapshot", offline=True)
    assert restored["status"] == "restored" and restored["manifest_sha256"] == result["manifest_sha256"]
    reopened = State(state.root)
    assert skill_assets.get(reopened, "demo", skill["digest"]) == skill
    assert (state.root / "empty directory").is_dir()
    assert (state.root / "额外 文件.txt").read_text(encoding="utf-8").startswith("preserve")
    assert raw.read_bytes() == b"Synthetic source snapshot\n"
    with reopened.connect() as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM memories")] == before
        assert db.execute("SELECT document FROM skill_versions").fetchone()[0] == original_skill


def test_v2_control_home_backup_does_not_restore_external_native_roots(registration, tmp_path):
    state, definition = registration
    definition.update(design_policy=design_policy())
    project = registrations.register(state, definition, 0)
    config = Path(definition['execution']['config_directory'])
    external = Path(definition['execution']['state_directory']) / 'ergora/task-approvals/original.json'
    external.parent.mkdir(parents=True)
    external.write_bytes(b'original external journal\n')
    target = tmp_path / 'control-snapshot'
    backed_up = backups.create(state.root, target, offline=True)
    manifest = json.loads((target / 'manifest.json').read_bytes())
    operation = project['registration']['operation_id']
    assert {'ergora.sqlite3', f'registrations/demo/{operation}.json',
            f'registrations/demo/{operation}.result.json'} <= set(manifest['files'])
    assert not set(native_registration.registration_paths('demo')) & set(manifest['files'])
    assert 'ergora/task-approvals/original.json' not in manifest['files']
    assert backed_up['database_schema_version'] == SCHEMA_VERSION
    # External state survives as it currently is; restoring the control home
    # makes no cross-root rollback promise for approvals or native projections.
    external.write_bytes(b'external journal after snapshot\n')
    marker = config / native_registration.registration_paths('demo')[0]
    marker_raw = marker.read_bytes()
    state.root.rename(tmp_path / 'kept-control')
    backups.restore(state.root, target, offline=True)
    reopened = State(state.root)
    assert reopened.project('demo') == project and registrations.status(reopened, 'demo')['consistent']
    assert external.read_bytes() == b'external journal after snapshot\n' and marker.read_bytes() == marker_raw


def test_legacy_wal_snapshot_is_created_before_upgrade_and_restores_the_original_schema(tmp_path):
    root = tmp_path / "legacy"
    root.mkdir()
    with closing(sqlite3.connect(root / "ergora.sqlite3")) as old:
        old.execute("PRAGMA journal_mode=WAL")
        old.execute("PRAGMA wal_autocheckpoint=0")
        old.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, document TEXT NOT NULL)")
        old.commit()
        old.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        encoded = '{"revision": 3, "original": "字节"}'
        with old:
            old.execute("INSERT INTO projects VALUES (?,?)", ("legacy", encoded))
        assert (root / "ergora.sqlite3-wal").stat().st_size > 0
        result = backups.create(root, tmp_path / "v0-backup", offline=True)
        assert result["database_schema_version"] == 0
        assert old.execute("PRAGMA user_version").fetchone()[0] == 0
        manifest = json.loads((tmp_path / "v0-backup/manifest.json").read_text())
        assert set(manifest["files"]) == {"ergora.sqlite3"}
    root.rename(tmp_path / "kept-v0")
    backups.restore(root, tmp_path / "v0-backup", offline=True)
    with closing(sqlite3.connect(root / "ergora.sqlite3")) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert db.execute("SELECT document FROM projects").fetchone()[0] == encoded
    assert State(root).project("legacy") == json.loads(encoded)


@pytest.mark.parametrize("mutation", ["changed", "missing", "extra", "directory", "mode"])
def test_verifier_rejects_asset_changes_before_creating_any_restore_target(archive_state, tmp_path, mutation):
    state, _, raw = archive_state
    target = tmp_path / "backup"
    backups.create(state.root, target, offline=True)
    copied = target / "data" / raw.relative_to(state.root)
    if mutation == "changed":
        copied.write_bytes(b"changed")
    elif mutation == "missing":
        copied.unlink()
    elif mutation == "extra":
        (target / "data/extra-file").write_bytes(b"extra")
    elif mutation == "directory":
        (target / "data/empty directory").rmdir()
    else:
        manifest = json.loads((target / "manifest.json").read_text())
        manifest["files"][copied.relative_to(target / "data").as_posix()]["mode"] ^= 0o100
        (target / "manifest.json").write_text(json.dumps(manifest))
    state.root.rename(tmp_path / "original-kept")
    with pytest.raises(ValueError, match="changed"):
        backups.restore(state.root, target, offline=True)
    assert not state.root.exists()


@pytest.mark.parametrize("mutation", ["version", "unsafe-file", "unsafe-directory", "platform", "database-version"])
def test_manifest_versions_paths_and_platform_are_checked(archive_state, tmp_path, mutation):
    state, _, _ = archive_state
    target = tmp_path / "backup"
    backups.create(state.root, target, offline=True)
    manifest = json.loads((target / "manifest.json").read_text())
    if mutation == "version":
        manifest["schema_version"] = 2
    elif mutation == "unsafe-file":
        manifest["files"]["../outside"] = manifest["files"]["ergora.sqlite3"]
    elif mutation == "unsafe-directory":
        manifest["directories"].append("C:\\outside")
    elif mutation == "platform":
        manifest["platform"] = "other-platform"
    else:
        manifest["database_schema_version"] = SCHEMA_VERSION + 1
    (target / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        backups.verify(target)


def test_database_to_asset_identity_is_checked_even_when_inventory_was_recomputed(archive_state, tmp_path):
    state, skill, _ = archive_state
    target = tmp_path / "backup"
    backups.create(state.root, target, offline=True)
    changed = target / "data" / Path(skill["path"]).relative_to(state.root) / "SKILL.md"
    changed.write_text("changed candidate\n")
    manifest = json.loads((target / "manifest.json").read_text())
    entry = manifest["files"][changed.relative_to(target / "data").as_posix()]
    entry.update(sha256=hashlib.sha256(changed.read_bytes()).hexdigest(), size=changed.stat().st_size)
    (target / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="Skill asset identity"):
        backups.verify(target)


def test_inconsistent_source_snapshot_is_not_published_as_a_valid_backup(archive_state, tmp_path):
    state, _, raw = archive_state
    raw.write_bytes(b"does not match the source row")
    with pytest.raises(ValueError, match="Source snapshot identity"):
        backups.create(state.root, tmp_path / "backup", offline=True)
    assert not (tmp_path / "backup").exists()


def test_detected_source_file_mutation_aborts_the_offline_snapshot(archive_state, tmp_path, monkeypatch):
    state, _, raw = archive_state
    original = backups._copy_regular_verified

    def change_source(root, relative_name, target, expected_details):
        result = original(root, relative_name, target, expected_details)
        if root / relative_name == raw:
            raw.write_bytes(b"source writer was still active")
        return result

    monkeypatch.setattr(backups, "_copy_regular_verified", change_source)
    with pytest.raises(ValueError, match="State files changed"):
        backups.create(state.root, tmp_path / "backup", offline=True)
    assert not (tmp_path / "backup").exists()


def test_failed_restore_staging_keeps_the_archive_and_does_not_create_home(archive_state, tmp_path, monkeypatch):
    state, _, _ = archive_state
    target = tmp_path / "backup"
    created = backups.create(state.root, target, offline=True)
    state.root.rename(tmp_path / "original-kept")
    original = backups._copy_regular_verified

    def fail_copy(root, relative_name, target_path, expected_details):
        original(root, relative_name, target_path, expected_details)
        raise OSError("injected restore copy failure")

    monkeypatch.setattr(backups, "_copy_regular_verified", fail_copy)
    with pytest.raises(OSError, match="injected restore copy failure"):
        backups.restore(state.root, target, offline=True)
    assert not state.root.exists()
    assert not list(tmp_path.glob(".ergora-restore-*"))
    assert backups.verify(target)["manifest_sha256"] == created["manifest_sha256"]


def test_offline_original_home_and_non_overwrite_are_enforced(archive_state, tmp_path):
    state, _, _ = archive_state
    target = tmp_path / "backup"
    with pytest.raises(ValueError, match="offline"):
        backups.create(state.root, target)
    with pytest.raises(ValueError, match="outside"):
        backups.create(state.root, state.root / "nested-backup", offline=True)
    backups.create(state.root, target, offline=True)
    with pytest.raises(ValueError, match="existing destinations"):
        backups.create(state.root, target, offline=True)
    with pytest.raises(ValueError, match="offline"):
        backups.restore(state.root, target)
    with pytest.raises(ValueError, match="nonexistent home"):
        backups.restore(state.root, target, offline=True)
    with pytest.raises(ValueError, match="original state home"):
        backups.restore(tmp_path / "different-home", target, offline=True)
    assert not (tmp_path / "different-home").exists()


def test_copy_failure_preserves_source_and_does_not_publish_a_partial_backup(archive_state, tmp_path, monkeypatch):
    state, skill, _ = archive_state
    original = backups._copy_regular_verified

    def fail_copy(root, relative_name, target, expected_details):
        original(root, relative_name, target, expected_details)
        raise OSError("injected copy failure")

    monkeypatch.setattr(backups, "_copy_regular_verified", fail_copy)
    with pytest.raises(OSError, match="injected copy failure"):
        backups.create(state.root, tmp_path / "backup", offline=True)
    assert not (tmp_path / "backup").exists()
    assert not list(tmp_path.glob(".ergora-backup-*"))
    assert skill_assets.get(state, "demo", skill["digest"]) == skill


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs an extra Windows privilege")
def test_source_and_archive_symlinks_are_rejected(archive_state, tmp_path):
    state, _, _ = archive_state
    external = tmp_path / "outside.txt"
    external.write_bytes(b"outside")
    link = state.root / "link"
    link.symlink_to(external)
    with pytest.raises(ValueError, match="symbolic links"):
        backups.create(state.root, tmp_path / "rejected", offline=True)
    link.unlink()
    backups.create(state.root, tmp_path / "backup", offline=True)
    (tmp_path / "backup/data/link").symlink_to(external)
    with pytest.raises(ValueError, match="symbolic links"):
        backups.verify(tmp_path / "backup")


@pytest.mark.skipif(os.name != "nt", reason="requires a real Windows junction")
def test_windows_junction_is_rejected_before_traversing_external_data(archive_state, tmp_path):
    state, _, _ = archive_state
    external = tmp_path / "external-directory"
    external.mkdir()
    (external / "outside.txt").write_bytes(b"outside")
    link = state.root / "junction"
    result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(external)], capture_output=True)
    assert result.returncode == 0, result.stderr
    try:
        with pytest.raises(ValueError, match="reparse points"):
            backups.create(state.root, tmp_path / "rejected", offline=True)
        assert not (tmp_path / "rejected").exists()
        assert (external / "outside.txt").read_bytes() == b"outside"
    finally:
        link.rmdir()


def test_cli_maintenance_does_not_create_or_migrate_state_implicitly(archive_state, tmp_path):
    state, _, _ = archive_state

    def cli(home, *arguments):
        return subprocess.run([sys.executable, "-m", "ergora", "--home", str(home), "ops", "state", *arguments],
                              capture_output=True, text=True, encoding="utf-8", timeout=20)

    absent = tmp_path / "absent"
    assert cli(absent, "info").returncode == 2 and not absent.exists()
    assert json.loads(cli(state.root, "info").stdout)["database_schema_version"] == SCHEMA_VERSION
    assert cli(state.root, "backup", str(tmp_path / "without-flag")).returncode == 2
    assert not (tmp_path / "without-flag").exists()
    assert cli(state.root, "backup", str(tmp_path / "backup"), "--offline").returncode == 0
    assert json.loads(cli(state.root, "verify-backup", str(tmp_path / "backup")).stdout)["status"] == "verified"
    state.root.rename(tmp_path / "original")
    result = cli(state.root, "restore", str(tmp_path / "backup"), "--offline")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "restored"


@pytest.mark.skipif(sys.platform != "linux", reason="Local Supervisor recovery is supported on Linux")
def test_recovery_scope_rejects_omitted_or_replaced_temporal_target(registration, tmp_path):
    state, definition = registration
    project = registrations.register(state, definition, 0)
    runtime = Path(definition["execution"]["state_directory"])
    runtime.mkdir(exist_ok=True)
    database = runtime / "temporal.sqlite3"
    payload = tmp_path / "original-temporal.sqlite3"
    with sqlite3.connect(payload) as db:
        db.execute("CREATE TABLE original (identity TEXT)")
        db.execute("INSERT INTO original VALUES ('first')")
    database.symlink_to("../original-temporal.sqlite3")
    expected = tmp_path / "scope.json"

    def inspect(*arguments):
        return subprocess.run([sys.executable, "-m", "ergora", "--home", str(state.root), "ops", "state",
                               "recovery-scope", project["id"], *arguments], capture_output=True,
                              text=True, encoding="utf-8", timeout=20)

    observed = inspect()
    assert observed.returncode == 0, observed.stderr
    expected.write_text(observed.stdout, encoding="utf-8")
    inventory = json.loads(observed.stdout)["inventory"]
    assert inventory["project"]["sha256"] == project["registration"]["sha256"]
    assert inventory["roots"]["repository"] == project["repo"]
    assert inventory["temporal"]["database"]["link"] == "../original-temporal.sqlite3"
    assert inventory["temporal"]["database"]["payload_path"] == str(payload)
    verified = inspect("--expected", str(expected))
    assert verified.returncode == 0, verified.stderr
    assert json.loads(verified.stdout) == {"status": "verified", "inventory": inventory}

    retained = tmp_path / "retained.sqlite3"
    payload.rename(retained)
    assert database.is_symlink() and not database.exists()
    missing = inspect("--expected", str(expected))
    assert missing.returncode == 2 and "Missing original local Temporal SQLite dependency" in missing.stderr
    assert str(payload) in missing.stderr and not payload.exists()

    with sqlite3.connect(payload) as db:
        db.execute("CREATE TABLE replacement (identity TEXT)")
    replaced = inspect("--expected", str(expected))
    assert replaced.returncode == 2 and "Restored temporal differs" in replaced.stderr
    payload.unlink()
    retained.rename(payload)
    assert inspect("--expected", str(expected)).returncode == 0


@pytest.mark.skipif(sys.platform != "linux", reason="Local Supervisor recovery is supported on Linux")
@pytest.mark.parametrize("promisor", [False, True], ids=["shared", "shared-promisor"])
def test_recovery_scope_verifies_shared_git_object_directories(registration, tmp_path, promisor):
    state, definition = registration
    repository = Path(definition["repo"])
    donor = tmp_path / "原对象库 original lender"
    intermediate = tmp_path / "intermediate"
    repository.rename(donor)
    offline = dict(os.environ, GIT_NO_LAZY_FETCH="1")

    def git(*arguments, check=True):
        return subprocess.run(["git", "-C", str(tmp_path), *arguments], capture_output=True, text=True,
                              env=offline, timeout=20, check=check)

    git("clone", "--shared", str(donor), str(intermediate))
    git("clone", "--shared", str(intermediate), str(repository))
    ancestor = git("-C", str(repository), "rev-parse", "HEAD").stdout.strip()
    git("-C", str(repository), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
        "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "New local head")
    git("-C", str(repository), "remote", "remove", "origin")
    if promisor:
        alternates = repository / ".git/objects/info/alternates"
        alternate_manifest = tmp_path / "original alternates file"
        # Indexing a promisor pack can also repack locally reachable links.
        # Keep the parent in the donor while installing the local HEAD pack.
        alternates.rename(alternate_manifest)
        command = ["git", "-C", str(repository)]
        head = git("-C", str(repository), "rev-parse", "HEAD").stdout
        pack = subprocess.run([*command, "pack-objects", "--stdout"], input=head.encode("ascii"),
                              capture_output=True, check=True, timeout=20).stdout
        subprocess.run([*command, "index-pack", "--stdin", "--promisor"], input=pack,
                       capture_output=True, check=True, timeout=20)
        git("-C", str(repository), "prune-packed")
        git("-C", str(repository), "remote", "add", "origin", str(intermediate))
        git("-C", str(repository), "config", "remote.origin.promisor", "true")
        git("-C", str(repository), "config", "remote.origin.partialclonefilter", "blob:none")
        alternates.symlink_to(alternate_manifest)
    project = registrations.register(state, definition, 0)
    runtime = Path(definition["execution"]["state_directory"])
    runtime.mkdir(exist_ok=True)
    with closing(sqlite3.connect(runtime / "temporal.sqlite3")) as db:
        db.execute("CREATE TABLE original (identity TEXT)")

    def inspect(*arguments):
        return subprocess.run([sys.executable, "-m", "ergora", "--home", str(state.root), "ops", "state",
                               "recovery-scope", project["id"], *arguments], capture_output=True,
                              text=True, encoding="utf-8", timeout=20)

    observed = inspect()
    assert observed.returncode == 0, observed.stderr
    inventory = json.loads(observed.stdout)["inventory"]
    objects = donor / ".git/objects"
    assert inventory["git"]["alternate_object_directories"] == sorted(
        [str(objects), str(intermediate / ".git/objects")])
    expected = tmp_path / "scope.json"
    expected.write_text(observed.stdout, encoding="utf-8")
    before = inspect("--expected", str(expected))
    assert before.returncode == 0 and json.loads(before.stdout)["status"] == "verified", before.stderr
    if promisor:
        assert inventory["git"]["alternate_file_targets"] == [str(alternate_manifest)]
        retained_manifest = alternate_manifest.rename(tmp_path / "retained alternates file")
        missing_target = inspect()
        assert missing_target.returncode == 2 and "Git alternates file target" in missing_target.stderr
        retained_manifest.rename(alternate_manifest)

    retained = objects.with_name("retained-objects")
    objects.rename(retained)
    assert git("-C", str(repository), "cat-file", "-e", inventory["git"]["head"]).returncode == 0
    assert git("-C", str(repository), "cat-file", "-e", ancestor, check=False).returncode != 0
    missing = inspect("--expected", str(expected))
    assert missing.returncode == 2 and str(objects) in missing.stderr

    objects.mkdir()
    empty = inspect("--expected", str(expected))
    assert empty.returncode == 2 and ancestor in empty.stderr
    objects.rmdir()
    retained.rename(objects)
    restored = inspect("--expected", str(expected))
    assert restored.returncode == 0 and json.loads(restored.stdout)["inventory"] == inventory, restored.stderr


@pytest.mark.skipif(sys.platform != "linux", reason="Local Supervisor recovery is supported on Linux")
@pytest.mark.parametrize("sidecars", [(), ("-wal",), ("-wal", "-shm")],
                         ids=["checkpointed", "committed-wal", "committed-wal-and-shm"])
def test_recovery_scope_reads_control_wal_without_writing_original(registration, sidecars):
    state, definition = registration
    database = state.root / "ergora.sqlite3"
    wal = database.with_name(database.name + "-wal")
    with closing(sqlite3.connect(database)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        project = registrations.register(state, definition, 0)
        if sidecars:
            paths = [database.with_name(database.name + suffix) for suffix in ("", *sidecars)]
            saved = {path: path.read_bytes() for path in paths}
            assert saved[wal]
    assert not wal.exists()
    if sidecars:
        # Keep the original committed database inputs with no live keeper.
        for path, content in saved.items():
            path.write_bytes(content)
    assert database.read_bytes()[18:20] == b"\x02\x02"
    with closing(sqlite3.connect(database.as_uri() + "?immutable=1", uri=True)) as main_only:
        assert main_only.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == (0 if sidecars else 1)

    runtime = Path(definition["execution"]["state_directory"])
    runtime.mkdir(exist_ok=True)
    with closing(sqlite3.connect(runtime / "temporal.sqlite3")) as db:
        db.execute("CREATE TABLE original (identity TEXT)")

    def original_inputs():
        return {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in state.root.glob("ergora.sqlite3*")}

    inputs = original_inputs()
    assert set(inputs) == {database.name + suffix for suffix in ("", *sidecars)}
    result = subprocess.run([sys.executable, "-m", "ergora", "--home", str(state.root), "ops", "state",
                             "recovery-scope", project["id"]], capture_output=True, text=True,
                            encoding="utf-8", timeout=20)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["inventory"]["project"]["sha256"] == project["registration"]["sha256"]
    assert original_inputs() == inputs


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink check in backup verify/restore")
def test_backups_verify_and_restore_refuse_symlink_and_preexisting_target(tmp_path):
    from ergora.operations import backups

    state = State(tmp_path / "home")
    destination = tmp_path / "backup-1"
    backups.create(state.root, destination, offline=True)
    assert backups.verify(destination)["status"] == "verified"
    with pytest.raises(ValueError, match="existing destinations|appeared"):
        backups.create(state.root, destination, offline=True)

    outside = tmp_path / "outside.txt"
    outside.write_text("do-not-follow", encoding="utf-8")
    injected = destination / "data" / "evil-link"
    injected.symlink_to(outside)
    with pytest.raises(ValueError, match="symbolic link"):
        backups.verify(destination)
    aside = tmp_path / "home-aside"
    state.root.rename(aside)
    with pytest.raises(ValueError, match="symbolic link"):
        backups.restore(state.root, destination, offline=True)
    assert not state.root.exists()


def test_sync_tree_skips_readonly_fsync_on_windows(tmp_path, monkeypatch):
    from ergora.operations import backups

    staged = tmp_path / "bundle"
    (staged / "data").mkdir(parents=True)
    (staged / "data" / "file.txt").write_text("payload", encoding="utf-8")

    def fail_if_called(*args, **kwargs):
        raise OSError(9, "Bad file descriptor")

    monkeypatch.setattr(backups.os, "name", "nt")
    monkeypatch.setattr(backups.os, "fsync", fail_if_called)
    backups._sync_tree(staged)


@pytest.mark.skipif(sys.platform != 'linux', reason='Local Supervisor recovery uses Linux')
def test_recovery_scope_observes_each_original_dispatch_checkpoint(registration):
    from fixtures.candidate_archive import save_export

    state, definition = registration
    exported = save_export(state, definition)
    runtime = Path(definition['execution']['state_directory'])
    with sqlite3.connect(runtime / 'temporal.sqlite3') as db:
        db.execute('CREATE TABLE original (identity TEXT)')
    folder = runtime / 'ergora/task-submissions'

    def inspect():
        return backups.recovery_scope(state.root, 'demo', task_id=exported['task_id'])['inventory']['submission']

    assert inspect()['run_id'] == exported['run_id']
    for suffix, status in [('result', 'unknown'), ('attempt', 'prepared'), ('intent', 'not_recorded')]:
        (folder / (exported['task_id'] + '.' + suffix + '.json')).unlink()
        before = {path: path.read_bytes() for path in folder.iterdir()}
        observed = inspect()
        assert observed['status'] == status and observed['run_id'] is None
        assert {path: path.read_bytes() for path in folder.iterdir()} == before


@pytest.mark.skipif(os.name == "nt", reason="Directory symlinks require Windows privileges")
def test_blob_backup_with_symlinked_temp_directory(tmp_path, monkeypatch):
    from ergora.storage.blobs import put_blob

    state = State(tmp_path / "home")
    put_blob(state, b"x" * 65_536)
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(link))
    archive = tmp_path / "archive"
    created = backups.create(state.root, archive, offline=True)
    assert created["status"] == "backed_up"
    assert backups.verify(archive)["manifest_sha256"] == created["manifest_sha256"]
    assert not list(real.iterdir())


def test_live_wal_rows_and_blob_files_restore_as_one_snapshot(tmp_path):
    from ergora.storage.blobs import get_blob, put_blob

    state = State(tmp_path / "home")
    archive = tmp_path / "archive"
    data = b"z" * 65_536
    digest = put_blob(state, data)
    with state.connect() as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        with state.transaction() as db:
            db.execute("INSERT INTO autopilot_runs(run_id, project, status, document, updated_at) "
                       "VALUES ('first', 'demo', 'completed', '{}', 'now')")
            db.execute("INSERT INTO autopilot_events VALUES ('first', 1, 'started', 'now', '{}')")
        assert (state.root / "ergora.sqlite3-wal").stat().st_size
        backups.create(state.root, archive, offline=True)
    state.root.rename(tmp_path / "saved")
    backups.restore(state.root, archive, offline=True)
    restored = State(state.root, read_only=True)
    assert get_blob(restored, digest) == data
    # Check persisted WAL format directly. An immutable reader does not open a journal.
    assert peek_header_ids(state.root / "ergora.sqlite3") == (SCHEMA_VERSION, APPLICATION_ID, True)
    with restored.connect() as db:
        assert db.execute("SELECT event FROM autopilot_events WHERE run_id='first'").fetchone()[0] == "started"
    (state.root / "blobs" / digest[:2] / digest).unlink()
    with pytest.raises((ValueError, FileNotFoundError)):
        backups.create(state.root, tmp_path / "incomplete", offline=True)
    assert not (tmp_path / "incomplete").exists()
