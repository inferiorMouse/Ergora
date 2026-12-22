"""State schema initialization, writer fencing, backup safety, and concurrency tests."""

import hashlib
import json
import os
import sqlite3
import struct
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

import ergora.operations.backups as state_backups
from ergora.configuration import projects
from ergora.storage import blobs
from ergora.storage import state as storage
from ergora.storage.state import State

CURRENT_TABLES = set(storage._TABLES)


def test_configured_home_does_not_probe_the_system_user_home(tmp_path, monkeypatch):
    def unavailable_home(cls):
        raise RuntimeError("Could not determine home directory")

    monkeypatch.setattr(Path, "home", classmethod(unavailable_home))
    explicit = tmp_path / "explicit"
    configured = tmp_path / "configured"
    platform_data = tmp_path / "platform"
    monkeypatch.setenv("ERGORA_HOME", str(configured))
    assert storage.resolve_home(explicit) == explicit
    assert storage.resolve_home() == configured

    monkeypatch.delenv("ERGORA_HOME")
    if sys.platform == "win32":
        monkeypatch.setenv("LOCALAPPDATA", str(platform_data))
        assert storage.resolve_home() == platform_data / "Ergora/data"
    else:
        monkeypatch.setenv("XDG_DATA_HOME", str(platform_data))
        assert storage.resolve_home() == platform_data / "ergora"


@pytest.mark.parametrize("empty_wal", [False, True])
def test_read_only_closed_database_keeps_sidecars_unchanged(tmp_path, empty_wal):
    state = State(tmp_path / "home")
    wal = state.root / "ergora.sqlite3-wal"
    if empty_wal:
        wal.touch()
    before = {item.name: item.stat().st_mtime_ns for item in state.root.iterdir()}
    with State(state.root, read_only=True).connect() as db:
        assert db.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 0
    assert {item.name: item.stat().st_mtime_ns for item in state.root.iterdir()} == before


def test_read_only_state_observes_live_wal_without_writer_access(tmp_path):
    state = State(tmp_path / 'home #read%')
    with state.connect() as writer:
        assert writer.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
        writer.execute('PRAGMA wal_autocheckpoint=0')
        writer.execute('INSERT INTO projects (id, document) VALUES (?, ?)', ('wal-project', '{"id":"wal-project"}'))
        writer.commit()
        reader = State(state.root, read_only=True)
        assert reader.project('wal-project') == {'id': 'wal-project'}
        with pytest.raises(sqlite3.OperationalError, match='readonly'), reader.connect() as db:
            db.execute('CREATE TABLE invalid_write (test TEXT)')


def test_read_query_discards_immutable_result_after_writer_commit(tmp_path):
    writer = State(tmp_path)
    reader = State(tmp_path, read_only=True)
    observed = []

    def count(db):
        observed.append(db.execute("SELECT count(*) FROM projects").fetchone()[0])
        if len(observed) == 1:
            other.execute("INSERT INTO projects VALUES ('demo', '{}')")
        return observed[-1]

    with writer.connect() as other:
        assert reader.read_query(count) == 1
    assert observed == [0, 1]


@pytest.mark.parametrize("phase", ["schema", "query"])
@pytest.mark.parametrize("changed", [False, True])
def test_read_query_retries_torn_database_only_when_changed(tmp_path, monkeypatch, phase, changed):
    writer = State(tmp_path)
    reader = State(tmp_path, read_only=True)
    inspect = storage.inspect_schema
    failure = sqlite3.DatabaseError("torn page")
    attempts = []

    def interrupt(db):
        attempts.append(db)
        if len(attempts) == 1:
            if changed:
                other.execute("INSERT INTO projects VALUES ('demo', '{}')")
            raise failure
        return inspect(db)

    def count(db):
        if phase == "query":
            interrupt(db)
        return db.execute("SELECT count(*) FROM projects").fetchone()[0]

    with writer.connect() as other:
        if phase == "schema":
            monkeypatch.setattr(storage, "inspect_schema", interrupt)
        if changed:
            assert reader.read_query(count) == 1
        else:
            with pytest.raises(sqlite3.DatabaseError) as caught:
                reader.read_query(count)
            assert caught.value is failure and len(attempts) == 1


def test_missing_wal_index_never_creates_shm_for_connect_read_query_or_verify_blob(tmp_path):
    writer = State(tmp_path / "writer")
    digest = blobs.put_blob(writer, b"evidence")
    home = tmp_path / "copy"
    home.mkdir()
    with writer.connect() as db:
        db.execute("INSERT INTO projects VALUES ('demo', '{}')")
        db.commit()
        for name in ("ergora.sqlite3", "ergora.sqlite3-wal"):
            (home / name).write_bytes((writer.root / name).read_bytes())
    reader = State(home, read_only=True)
    message = "Cannot inspect a WAL without its shared index"
    with pytest.raises(storage.WalWithoutShmError, match=message), reader.connect():
        pytest.fail("Forensic inspection must leave the missing index untouched")
    assert not (home / "ergora.sqlite3-shm").exists()
    with pytest.raises(storage.WalWithoutShmError, match=message):
        reader.project("demo")
    assert not (home / "ergora.sqlite3-shm").exists()
    with pytest.raises(storage.WalWithoutShmError, match=message):
        blobs.verify_blob(reader, digest)
    assert not (home / "ergora.sqlite3-shm").exists()


@pytest.fixture
def uninitialized_home(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    document = {"schema_version": 1, "id": "demo", "repo": str(tmp_path), "revision": 3,
                "bindings": {"reviewer": {"tool": "codex"}}}
    with closing(sqlite3.connect(root / "ergora.sqlite3")) as db, db:
        db.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, document TEXT NOT NULL)")
        db.execute("INSERT INTO projects VALUES (?,?)", ("demo", json.dumps(document)))
        db.execute("CREATE TABLE custom_extra (value TEXT)")
        db.execute("INSERT INTO custom_extra VALUES ('preserved')")
        db.execute("CREATE INDEX custom_project_index ON projects(document)")
        db.execute("CREATE TRIGGER custom_trigger AFTER INSERT ON custom_extra BEGIN SELECT 1; END")
    asset = root / "sources/demo/synthetic.raw"
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b"synthetic source, not a real user asset\n")
    return root, document


@pytest.mark.parametrize('read_only', (False, True))
def test_existing_state_never_migrates_an_uninitialized_database(uninitialized_home, read_only):
    home, document = uninitialized_home
    database = home / 'ergora.sqlite3'
    original = database.read_bytes()
    reader = State(home, read_only=read_only, existing_only=True)
    with pytest.raises(ValueError, match='Unsupported database schema'):
        reader.project(document['id'])
    assert database.read_bytes() == original
    assert not (home / '.schema.lock').exists()
    assert not (home / 'backups').exists()


def test_existing_writer_never_creates_a_database(tmp_path):
    with pytest.raises(ValueError, match='No existing Ergora state'):
        State(tmp_path, existing_only=True)
    assert not (tmp_path / '.schema.lock').exists()
    state = State(tmp_path)
    existing = State(state.root, existing_only=True)
    database = state.root / 'ergora.sqlite3'
    database.rename(database.with_suffix('.saved'))
    with pytest.raises(sqlite3.OperationalError), existing.connect(timeout=0):
        pytest.fail('Opening an existing writer recreated a removed database')
    assert not database.exists()


def test_new_state_has_complete_schema_without_lazy_ddl_or_backup(tmp_path):
    state = State(tmp_path / "new")
    with state.connect() as db:
        assert storage.SCHEMA_VERSION == 3
        assert db.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        assert db.execute("PRAGMA application_id").fetchone()[0] == storage.APPLICATION_ID
        assert {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} == CURRENT_TABLES
        assert CURRENT_TABLES.isdisjoint(storage._RETIRED_ERG3_TABLES)
        assert db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='autopilot_event_kind' AND tbl_name='autopilot_events'"
        ).fetchone() is not None
        assert db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='issue_task_links_target'"
        ).fetchone() is None
        triggers = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        assert triggers == storage._EXPECTED_TRIGGERS.keys()
        assert not any(name.startswith("ergora_writer_v") for name in triggers)
    State(state.root)
    assert not (state.root / "backups").exists()


_PRE_B8B_RETIRED_TABLE_DDL = {
    "issue_snapshots": "(project TEXT NOT NULL, sha TEXT NOT NULL, first_observed_at TEXT NOT NULL, document TEXT NOT NULL, PRIMARY KEY(project,sha))",
    "issue_task_links": "(project TEXT NOT NULL, snapshot TEXT NOT NULL, task_id TEXT NOT NULL, creation_sha TEXT NOT NULL, sha TEXT NOT NULL, document TEXT NOT NULL, PRIMARY KEY(project,snapshot,task_id,creation_sha), UNIQUE(project,sha))",
    "issue_writebacks": "(project TEXT NOT NULL, sha TEXT NOT NULL, scope TEXT NOT NULL, document TEXT NOT NULL, attempt TEXT, result TEXT, PRIMARY KEY(project,sha), UNIQUE(project,scope))",
    "issue_writeback_observations": "(project TEXT NOT NULL, write_sha TEXT NOT NULL, sha TEXT NOT NULL, document TEXT NOT NULL, PRIMARY KEY(project,write_sha,sha))",
    "candidate_review_links": "(project TEXT NOT NULL, scope TEXT NOT NULL, sha TEXT NOT NULL, document TEXT NOT NULL, PRIMARY KEY(project,scope), UNIQUE(project,sha))",
}


def test_existing_erg3_database_with_retired_issue_tables_opens_and_backs_up_cleanly(tmp_path):
    """Fresh ERG3 DBs omit the 5 retired issue tables; pre-B8b ERG3 DBs containing them still open and back up."""
    fresh = State(tmp_path / "fresh-erg3")
    with fresh.connect() as db:
        fresh_tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert fresh_tables.isdisjoint(_PRE_B8B_RETIRED_TABLE_DDL)

    # Construct a pre-B8b ERG3 database containing all 5 retired tables, their 15 writer triggers, and index.
    legacy_home = tmp_path / "pre-b8b-erg3"
    legacy_home.mkdir()
    all_tables = {**storage._TABLES, **_PRE_B8B_RETIRED_TABLE_DDL}
    with closing(sqlite3.connect(legacy_home / "ergora.sqlite3")) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(f"PRAGMA application_id={storage.APPLICATION_ID}")
        db.execute(f"PRAGMA user_version={storage.SCHEMA_VERSION}")
        db.create_function("ergora_writer_schema_version", 0, lambda: storage.APPLICATION_ID, deterministic=True)
        for table, declaration in all_tables.items():
            db.execute(f'CREATE TABLE "{table}" {declaration}')
        for sql in storage._writer_fences(all_tables, storage.APPLICATION_ID).values():
            db.execute(sql)
        db.execute("CREATE INDEX issue_task_links_target ON issue_task_links(project,task_id,sha)")
        db.execute("CREATE INDEX autopilot_event_kind ON autopilot_events(run_id,event,seq)")
        db.execute("INSERT INTO projects VALUES ('demo', ?)", (json.dumps({"id": "demo", "revision": 1}),))
        db.execute(
            "INSERT INTO issue_snapshots VALUES ('demo', ?, '2026-11-11T00:00:00Z', '{}')",
            ("a" * 64,),
        )

    # 1. Read-only open works without mutating or failing on the 5 harmless extra tables/triggers.
    ro = State(legacy_home, read_only=True)
    assert ro.project("demo") == {"id": "demo", "revision": 1}

    # 2. Writable open works and can transact without triggering migration backups.
    rw = State(legacy_home)
    with rw.transaction() as db:
        db.execute("UPDATE projects SET document=? WHERE id='demo'", (json.dumps({"id": "demo", "revision": 2}),))
    assert rw.project("demo")["revision"] == 2
    assert not (legacy_home / "backups").exists()

    # 3. Backup info, create, verify, and restore all succeed cleanly.
    info = state_backups.info(legacy_home)
    assert info["supported"] is True and info["database_schema_version"] == storage.SCHEMA_VERSION
    archive = tmp_path / "pre-b8b-archive"
    created = state_backups.create(legacy_home, archive, offline=True)
    assert created["database_schema_version"] == storage.SCHEMA_VERSION
    verified = state_backups.verify(archive)
    assert verified["manifest_sha256"] == created["manifest_sha256"]
    legacy_home.rename(tmp_path / "pre-b8b-moved")
    state_backups.restore(legacy_home, archive, offline=True)
    assert State(legacy_home, read_only=True).project("demo")["revision"] == 2

    # 4. Dropping a writer trigger on a present retired table fails closed across open modes and backups.
    with closing(sqlite3.connect(legacy_home / "ergora.sqlite3")) as db, db:
        db.execute('DROP TRIGGER "ergora_writer_issue_snapshots_insert"')
    with pytest.raises(ValueError, match=f"Unsupported database schema {storage.SCHEMA_VERSION}"):
        State(legacy_home)
    for read_only in (True, False):
        existing = State(legacy_home, read_only=read_only, existing_only=True)
        with pytest.raises(ValueError, match=f"Unsupported database schema {storage.SCHEMA_VERSION}"), existing.connect():
            pass
    dropped_info = state_backups.info(legacy_home)
    assert dropped_info["supported"] is False
    with pytest.raises(ValueError, match=f"Unsupported state database schema {storage.SCHEMA_VERSION}"):
        state_backups.create(legacy_home, tmp_path / "dropped-trigger-archive", offline=True)

    # 5. Replacing a retired-table trigger with tampered SQL also fails closed across open modes and backups.
    with closing(sqlite3.connect(legacy_home / "ergora.sqlite3")) as db, db:
        db.execute(
            'CREATE TRIGGER "ergora_writer_issue_snapshots_insert" BEFORE INSERT ON "issue_snapshots" '
            "WHEN ergora_writer_schema_version() IS NOT 1 BEGIN SELECT RAISE(ABORT, 'tampered'); END"
        )
    with pytest.raises(ValueError, match=f"Unsupported database schema {storage.SCHEMA_VERSION}"):
        State(legacy_home)
    for read_only in (True, False):
        existing = State(legacy_home, read_only=read_only, existing_only=True)
        with pytest.raises(ValueError, match=f"Unsupported database schema {storage.SCHEMA_VERSION}"), existing.connect():
            pass
    assert state_backups.info(legacy_home)["supported"] is False


@pytest.fixture
def v2_home(tmp_path):
    """Reproduce the consolidated ERG2 schema and its original writer token."""
    home = tmp_path / "v2"
    home.mkdir()
    tables = {
        **storage._TABLES,
        **_PRE_B8B_RETIRED_TABLE_DDL,
        "kernel_runs": "(id TEXT PRIMARY KEY, project TEXT, document TEXT)",
        "memory_mirrors": "(project TEXT, endpoint TEXT, id TEXT, revision INTEGER, binding TEXT NOT NULL, PRIMARY KEY(project, endpoint, id))",
    }
    assert len(tables) == 25
    with closing(sqlite3.connect(home / "ergora.sqlite3")) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA application_id=0x45524732")
        db.execute("PRAGMA user_version=2")
        db.create_function("ergora_writer_schema_version", 0, lambda: 0x45524732)
        for table, declaration in tables.items():
            db.execute(f'CREATE TABLE "{table}" {declaration}')
            for op in ("INSERT", "UPDATE", "DELETE"):
                db.execute(f'''CREATE TRIGGER "ergora_writer_{table}_{op.lower()}"
            BEFORE {op} ON "{table}"
            WHEN ergora_writer_schema_version() IS NOT 1163020082
            BEGIN SELECT RAISE(ABORT, 'Incompatible Ergora writer; upgrade before writing'); END''')
        db.execute("CREATE INDEX issue_task_links_target ON issue_task_links(project,task_id,sha)")
        db.execute("CREATE INDEX autopilot_event_kind ON autopilot_events(run_id,event,seq)")
        db.execute("INSERT INTO projects VALUES ('demo',?)", ('{ "revision": 2 }',))
        db.execute("INSERT INTO agent_runs VALUES ('a','demo','{}')")
        db.execute("INSERT INTO autopilot_runs(run_id,project,status,document,updated_at) VALUES ('r','demo','needs_reconciliation','{}','now')")
        db.execute("INSERT INTO autopilot_events VALUES ('r',1,'reserved','now','{}')")
        db.execute("CREATE TABLE extra (id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO extra VALUES (7)")
    return home


def test_v2_database_is_refused_fail_fast_without_mutating_bytes_or_wal(v2_home, tmp_path):
    before = _snapshot_dir(v2_home)
    with pytest.raises(ValueError, match="Unsupported database schema 2"):
        State(v2_home)
    for read_only in (False, True):
        existing = State(v2_home, read_only=read_only, existing_only=True)
        with pytest.raises(ValueError, match="Unsupported database schema 2"), existing.connect():
            pytest.fail("Legacy v2 database must never open")
    info = state_backups.info(v2_home)
    assert info["database_schema_version"] == 2
    assert info["supported"] is False and info["upgrade_required"] is False
    with pytest.raises(ValueError, match="Unsupported state database schema 2"):
        state_backups.create(v2_home, tmp_path / "archive-v2", offline=True)
    assert _snapshot_dir(v2_home) == before
    assert not (v2_home / ".schema.lock").exists()
    assert not (v2_home / "backups").exists()


@pytest.mark.parametrize("journal_mode", ["delete", "wal"])
def test_schema_init_preserves_rows_extra_objects_assets_and_restorable_backup(uninitialized_home, journal_mode):
    root, document = uninitialized_home
    asset = root / "sources/demo/synthetic.raw"
    original_asset = hashlib.sha256(asset.read_bytes()).hexdigest()
    with closing(sqlite3.connect(root / "ergora.sqlite3")) as db:
        assert db.execute(f"PRAGMA journal_mode={journal_mode}").fetchone()[0] == journal_mode
        original = list(db.iterdump())
    archive = root.parent / 'pre-init-archive'
    result = state_backups.create(root, archive, offline=True)
    assert result['database_schema_version'] == 0
    assert state_backups.verify(archive)['manifest_sha256'] == result['manifest_sha256']
    state = State(root)
    assert state.project("demo") == document
    backups = list((root / "backups").glob("schema-v0-*.sqlite3"))
    assert len(backups) == 1
    with closing(sqlite3.connect(backups[0])) as backup:
        assert backup.execute("PRAGMA user_version").fetchone()[0] == 0
        assert backup.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert list(backup.iterdump()) == original
        with backup:
            backup.execute("UPDATE projects SET document=document WHERE id='demo'")
    with state.connect() as db:
        assert db.execute("SELECT value FROM custom_extra").fetchone()[0] == "preserved"
        assert {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'custom_%'")} == {
            "custom_extra", "custom_project_index", "custom_trigger"}
    assert hashlib.sha256(asset.read_bytes()).hexdigest() == original_asset
    assert State(root).project("demo") == document
    assert list((root / "backups").glob("*.sqlite3")) == backups


def test_unauthenticated_and_incompatible_writers_are_fenced_on_all_tables(uninitialized_home):
    root, document = uninitialized_home
    with closing(sqlite3.connect(root / "ergora.sqlite3")) as old:
        old.execute("SELECT * FROM projects").fetchall()
        state = State(root)
        for table in CURRENT_TABLES:
            column = old.execute(f'PRAGMA table_info("{table}")').fetchone()[1]
            for sql in (f'INSERT INTO "{table}" DEFAULT VALUES', f'UPDATE "{table}" SET "{column}"="{column}"',
                        f'DELETE FROM "{table}"'):
                with pytest.raises(sqlite3.OperationalError, match="ergora_writer_schema_version"), old:
                    old.execute(sql)
        assert json.loads(old.execute("SELECT document FROM projects").fetchone()[0]) == document
        for version in (0, 1, 6, storage.SCHEMA_VERSION + 1, None):
            old.create_function("ergora_writer_schema_version", 0, lambda version=version: version)
            with pytest.raises(sqlite3.IntegrityError, match="Incompatible Ergora writer"), old:
                old.execute("UPDATE projects SET document=document")
    with state.connect() as db:
        db.execute("UPDATE projects SET document=document WHERE id='demo'")
    assert state.project("demo") == document


def test_failed_init_rolls_back_ddl_version_and_writer_guards(uninitialized_home, monkeypatch):
    root, document = uninitialized_home
    with closing(sqlite3.connect(root / 'ergora.sqlite3')) as db:
        original = list(db.iterdump())
    migrate = storage._init_schema

    def interrupted(db):
        migrate(db)
        db.execute("CREATE TABLE interrupted_marker (value TEXT)")
        raise RuntimeError("injected migration interruption")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_init_schema", interrupted)
        with pytest.raises(RuntimeError, match="injected migration interruption"):
            State(root)
    with closing(sqlite3.connect(root / "ergora.sqlite3")) as db, db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert list(db.iterdump()) == original
        db.execute("UPDATE projects SET document=document")
    assert len(list((root / "backups").glob("*.sqlite3"))) == 1
    assert State(root).project("demo") == document


def test_abrupt_process_exit_during_init_recovers_the_old_transaction(uninitialized_home):
    root, document = uninitialized_home
    with closing(sqlite3.connect(root / 'ergora.sqlite3')) as db:
        original = list(db.iterdump())
    code = '''import os,sys
from pathlib import Path
from ergora.storage import state
original=state._init_schema
def crash(db):
 original(db)
 os._exit(19)
state._init_schema=crash
state.State(Path(sys.argv[1]))
'''
    child = subprocess.run([sys.executable, "-c", code, str(root)], capture_output=True, text=True, timeout=20)
    assert child.returncode == 19, child.stderr
    with closing(sqlite3.connect(root / "ergora.sqlite3")) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert list(db.iterdump()) == original
    assert State(root).project("demo") == document


def test_backup_failure_prevents_any_migration(uninitialized_home, monkeypatch):
    root, document = uninitialized_home
    connect = sqlite3.connect

    def fail_backup(path, *args, **kwargs):
        if Path(str(path)).parent == root / "backups":
            Path(path).write_bytes(b"incomplete backup")
            raise sqlite3.OperationalError("injected backup storage failure")
        return connect(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(storage.sqlite3, "connect", fail_backup)
        with pytest.raises(ValueError, match="No complete pre-migration DB backup.*injected backup storage failure"):
            State(root)
    with closing(sqlite3.connect(root / "ergora.sqlite3")) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert json.loads(db.execute("SELECT document FROM projects").fetchone()[0]) == document
    assert not list((root / "backups").iterdir())


def test_unknown_layout_and_newer_versions_are_rejected_without_rewriting(tmp_path):
    invalid = tmp_path / "invalid"
    invalid.mkdir()
    with closing(sqlite3.connect(invalid / "ergora.sqlite3")) as db:
        db.execute("CREATE TABLE projects (id TEXT)")
    with pytest.raises(ValueError, match="Unsupported table layout: projects"):
        State(invalid)
    with closing(sqlite3.connect(invalid / "ergora.sqlite3")) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert len(db.execute("PRAGMA table_info(projects)").fetchall()) == 1
    state = State(tmp_path / "future")
    with state.connect() as db:
        db.execute(f"PRAGMA user_version={storage.SCHEMA_VERSION + 1}")
    original = (state.root / "ergora.sqlite3").read_bytes()
    with pytest.raises(ValueError, match=f"Unsupported database schema {storage.SCHEMA_VERSION + 1}"):
        State(state.root)
    with (
        pytest.raises(ValueError, match=f"Unsupported database schema {storage.SCHEMA_VERSION + 1}"),
        state.connect(),
    ):
        pytest.fail("A stale State instance must not open the newer schema")
    assert (state.root / "ergora.sqlite3").read_bytes() == original
    assert not (state.root / "backups").exists()


def test_parallel_init_and_project_revision_conflict_are_serialized(uninitialized_home):
    root, document = uninitialized_home
    code = '''import sys
from pathlib import Path
import ergora.configuration.projects as projects
from ergora.storage.state import State
state=State(Path(sys.argv[1]))
try:
 projects.bind(state,"demo","reviewer",{"tool":"codex","model":sys.argv[2]},3)
except ValueError as error:
 if "revision changed" not in str(error): raise
 print("conflict")
else: print("saved")
'''
    children = [subprocess.Popen([sys.executable, "-c", code, str(root), model], stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True) for model in ("model-a", "model-b")]
    try:
        outcomes = [child.communicate(timeout=30) for child in children]
        assert all(child.returncode == 0 for child in children), outcomes
        assert sorted(output.strip() for output, _ in outcomes) == ["conflict", "saved"]
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)
    current = State(root).project("demo")
    assert current["revision"] == document["revision"] + 1
    assert current["bindings"].keys() == document["bindings"].keys()
    assert projects.native_authority_revision(current, "reviewer") == current["revision"]
    assert projects.native_authority_revision(current, "implementer") == document["revision"]
    assert len(list((root / "backups").glob("*.sqlite3"))) == 1


def _snapshot_dir(directory: Path) -> dict[str, tuple[int, str]]:
    return {
        entry.name: (entry.stat().st_size, hashlib.sha256(entry.read_bytes()).hexdigest())
        for entry in sorted(directory.iterdir())
        if entry.is_file()
    }


def _build_legacy_home(tmp_path: Path, version: int, mode: str) -> Path:
    tables = list(storage._TABLES)
    staging = tmp_path / f"stage-v{version}-{mode}"
    staging.mkdir()
    target = tmp_path / f"legacy-v{version}-{mode}"
    target.mkdir()
    writer = sqlite3.connect(staging / "ergora.sqlite3")
    try:
        if mode != "delete":
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
        for table in tables:
            writer.execute(f'CREATE TABLE "{table}" {storage._TABLES[table]}')
            for operation in ("INSERT", "UPDATE", "DELETE"):
                writer.execute(
                    f'CREATE TRIGGER "ergora_writer_v{version}_{table}_{operation.lower()}" '
                    f'BEFORE {operation} ON "{table}" WHEN ergora_writer_schema_version() IS NOT {version} '
                    "BEGIN SELECT RAISE(ABORT, 'Incompatible Ergora writer'); END"
                )
        writer.create_function("ergora_writer_schema_version", 0, lambda: version, deterministic=True)
        writer.execute("INSERT INTO projects VALUES (?, ?)", ("demo", '{"id":"demo"}'))
        writer.execute(f"PRAGMA user_version={version}")
        writer.commit()
        if mode == "delete":
            writer.close()
            (target / "ergora.sqlite3").write_bytes((staging / "ergora.sqlite3").read_bytes())
        else:
            # Copy while writer holds the WAL uncheckpointed to simulate on-disk WAL state.
            files = ("ergora.sqlite3", "ergora.sqlite3-wal", "ergora.sqlite3-shm") if mode == "wal-with-shm" else ("ergora.sqlite3", "ergora.sqlite3-wal")
            for name in files:
                src = staging / name
                assert src.exists(), f"expected {name} in WAL staging dir"
                (target / name).write_bytes(src.read_bytes())
    finally:
        writer.close()
    return target


@pytest.mark.parametrize("legacy_version", [1, 6])
@pytest.mark.parametrize("mode", ["delete", "wal-with-shm", "wal-no-shm"])
def test_legacy_v1_and_v6_databases_are_refused_without_mutating_bytes_or_wal(tmp_path, legacy_version, mode):
    home = _build_legacy_home(tmp_path, legacy_version, mode)
    before = _snapshot_dir(home)

    with pytest.raises(ValueError, match=f"Unsupported database schema {legacy_version}"):
        State(home)
    for read_only in (False, True):
        existing = State(home, read_only=read_only, existing_only=True)
        with pytest.raises(ValueError, match=f"Unsupported database schema {legacy_version}"), existing.connect():
            pytest.fail("Legacy database must never open")
    info = state_backups.info(home)
    assert info["database_schema_version"] == legacy_version
    assert info["supported"] is False and info["upgrade_required"] is False
    with pytest.raises(ValueError, match=f"Unsupported state database schema {legacy_version}"):
        state_backups.create(home, tmp_path / f"out-{legacy_version}-{mode}", offline=True)

    assert _snapshot_dir(home) == before
    assert not (home / ".schema.lock").exists()
    assert not (home / "backups").exists()


@pytest.mark.parametrize("tamper", ["missing-table", "missing-index", "legacy-trigger"])
def test_tampered_consolidated_baseline_is_refused(tmp_path, tamper):
    state = State(tmp_path / tamper)
    with closing(sqlite3.connect(state.root / "ergora.sqlite3")) as db, db:
        if tamper == "missing-table":
            db.execute("DROP TABLE drafts")
        elif tamper == "missing-index":
            db.execute("DROP INDEX autopilot_event_kind")
        else:
            db.execute(
                'CREATE TRIGGER "ergora_writer_v1_projects_insert" BEFORE INSERT ON "projects" '
                "WHEN ergora_writer_schema_version() IS NOT 1 BEGIN SELECT RAISE(ABORT, 'old'); END"
            )
    with pytest.raises(ValueError, match=f"Unsupported database schema {storage.SCHEMA_VERSION}"):
        State(state.root)
    with pytest.raises(ValueError, match=f"Unsupported database schema {storage.SCHEMA_VERSION}"), state.connect():
        pytest.fail("Tampered baseline must not open")
    assert state_backups.info(state.root)["supported"] is False


def _synthetic_sqlite_page1(*, page_size: int, user_version: int, app_id: int, wal: bool = True) -> bytes:
    header = bytearray(page_size)
    header[0:16] = b"SQLite format 3\x00"
    struct.pack_into(">H", header, 16, 1 if page_size == 65536 else page_size)
    header[18:20] = b"\x02\x02" if wal else b"\x01\x01"
    struct.pack_into(">i", header, 60, user_version)
    struct.pack_into(">i", header, 68, app_id)
    return bytes(header)


def _synthetic_wal(page_size: int, frames: list[tuple[int, int, bytes]], *, big_endian: bool) -> bytes:
    magic = 0x377F0683 if big_endian else 0x377F0682
    salt1, salt2 = 0x11223344, 0x55667788
    prefix = struct.pack(">6I", magic, 3007000, page_size, 0, salt1, salt2)
    s0, s1 = storage._wal_checksum(prefix, 0, 0, big_endian=big_endian)
    chunks = [prefix + struct.pack(">2I", s0, s1)]
    for pgno, db_size, payload in frames:
        head8 = struct.pack(">2I", pgno, db_size)
        s0, s1 = storage._wal_checksum(head8, s0, s1, big_endian=big_endian)
        s0, s1 = storage._wal_checksum(payload, s0, s1, big_endian=big_endian)
        chunks.append(head8 + struct.pack(">4I", salt1, salt2, s0, s1) + payload)
    return b"".join(chunks)


def test_peek_header_ids_ignores_uncommitted_wal_and_supports_big_endian_65536_pages(tmp_path):
    db_path = tmp_path / "be65k.sqlite3"
    page_size = 65536
    base_page = _synthetic_sqlite_page1(page_size=page_size, user_version=1, app_id=storage.APPLICATION_ID, wal=True)
    committed_legacy = _synthetic_sqlite_page1(page_size=page_size, user_version=6, app_id=0, wal=True)
    uncommitted_new = _synthetic_sqlite_page1(page_size=page_size, user_version=1, app_id=storage.APPLICATION_ID, wal=True)
    db_path.write_bytes(base_page)

    wal_path = tmp_path / "be65k.sqlite3-wal"
    # Frame 1 commits legacy v6; Frame 2 writes page 1 with db_size=0 (uncommitted) and must be ignored.
    wal_path.write_bytes(
        _synthetic_wal(
            page_size,
            [(1, 1, committed_legacy), (1, 0, uncommitted_new)],
            big_endian=True,
        )
    )
    assert storage.peek_header_ids(db_path) == (6, 0, True)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink refusal test")
@pytest.mark.parametrize("target_kind", ["db", "wal"])
def test_symlinked_state_database_or_wal_fails_closed_without_mutating_target(tmp_path, target_kind):
    real_root = tmp_path / "real"
    real_root.mkdir()
    target_home = _build_legacy_home(real_root, 6, "wal-no-shm")
    before = _snapshot_dir(target_home)
    linked_home = tmp_path / f"linked-{target_kind}"
    linked_home.mkdir()
    if target_kind == "db":
        os.symlink(target_home / "ergora.sqlite3", linked_home / "ergora.sqlite3")
    else:
        (linked_home / "ergora.sqlite3").write_bytes((target_home / "ergora.sqlite3").read_bytes())
        os.symlink(target_home / "ergora.sqlite3-wal", linked_home / "ergora.sqlite3-wal")

    with pytest.raises(ValueError, match="ordinary file without symlinks"):
        State(linked_home)
    existing = State(linked_home, read_only=True, existing_only=True)
    with pytest.raises(ValueError, match="ordinary file without symlinks"), existing.connect():
        pytest.fail("Symlinked state database or WAL must never open")
    assert _snapshot_dir(target_home) == before


def test_backup_verify_refuses_legacy_v1_archive_without_application_id(tmp_path):
    state = State(tmp_path / "source")
    archive = tmp_path / "legacy-v1-backup"
    state_backups.create(state.root, archive, offline=True)
    backup_db = archive / "data/ergora.sqlite3"
    with closing(sqlite3.connect(backup_db)) as db, db:
        db.execute("PRAGMA application_id=0")
        db.execute("PRAGMA user_version=1")
    manifest_path = archive / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw = backup_db.read_bytes()
    manifest["files"]["ergora.sqlite3"]["size"] = len(raw)
    manifest["files"]["ergora.sqlite3"]["sha256"] = hashlib.sha256(raw).hexdigest()
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="mismatched or unsupported"):
        state_backups.verify(archive)


def test_nested_connect_and_state_init_preserve_begin_immediate_lock(tmp_path):
    state = State(tmp_path / "lock-home")
    with state.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        # Both nested State.connect() and re-instantiating State() must keep POSIX fcntl locks intact.
        with state.connect() as nested:
            assert nested.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
        State(state.root)
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sqlite3, sys; c = sqlite3.connect(sys.argv[1], timeout=0.05); c.execute('BEGIN IMMEDIATE')",
                str(state.root / "ergora.sqlite3"),
            ],
            capture_output=True,
            text=True,
        )
        assert probe.returncode != 0 and "locked" in probe.stderr.lower()


def test_wal_connections_and_explicit_transaction_boundaries(tmp_path):
    state = State(tmp_path)
    reader = State(state.root, read_only=True)
    assert storage.peek_header_ids(state.root / "ergora.sqlite3") == (storage.SCHEMA_VERSION, storage.APPLICATION_ID, True)
    for selected in (state, reader, State(state.root, existing_only=True)):
        with selected.connect() as db:
            assert db.isolation_level is None and not db.in_transaction
            if not selected.read_only:
                assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert db.execute("PRAGMA synchronous").fetchone()[0] == 2
            assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            strict = {row[1] for row in db.execute("PRAGMA table_list") if row[5]}
            assert {"autopilot_runs", "autopilot_events", "external_operations", "artifact_blobs"} <= strict
    with pytest.raises(RuntimeError, match="interrupt"), state.transaction() as writer:
        assert writer.in_transaction
        writer.execute("INSERT INTO projects VALUES ('pending','{}')")
        with pytest.raises(ValueError, match="Unknown project"):
            reader.project("pending")
        with pytest.raises(sqlite3.OperationalError, match="locked"), state.transaction(timeout=0):
            pytest.fail("A second writer entered a reserved transaction")
        raise RuntimeError("interrupt")
    with pytest.raises(ValueError, match="Unknown project"):
        state.project("pending")
    with state.transaction() as db:
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute("INSERT INTO autopilot_events VALUES ('missing',1,'start','now','{}')")
        with pytest.raises(sqlite3.IntegrityError, match="INTEGER"):
            db.execute("INSERT INTO artifact_blobs VALUES ('a','wrong','text/plain',NULL,NULL,'now')")
    pid, started, boot = storage.owner_epoch()
    assert pid == os.getpid() and started > 0 and boot and (pid, started, boot) == storage.owner_epoch()


@pytest.mark.parametrize("size", [0, 65_535, 65_536, 80_000])
def test_blob_storage_and_corruption_detection(tmp_path, size):
    from ergora.storage.blobs import get_blob, put_blob

    state = State(tmp_path)
    payload = os.urandom(size)
    digest = hashlib.sha256(payload).hexdigest()
    assert put_blob(state, payload) == put_blob(state, payload) == digest
    assert get_blob(State(tmp_path, read_only=True), digest) == payload
    with state.connect() as db:
        row, = db.execute("SELECT * FROM artifact_blobs")
    path = tmp_path / "blobs" / digest[:2] / digest
    if size < 65_536:
        assert row["inline_blob"] == payload and row["cas_relpath"] is None and not path.exists()
        with state.transaction() as db:
            db.execute("UPDATE artifact_blobs SET inline_blob=?", (b"corrupt",))
    else:
        assert row["inline_blob"] is None and row["cas_relpath"] == path.relative_to(tmp_path).as_posix()
        assert path.read_bytes() == payload
        path.write_bytes(bytes([payload[0] ^ 1]) + payload[1:])
    with pytest.raises(ValueError, match="digest mismatch"):
        get_blob(state, digest)
    with pytest.raises(ValueError, match="digest mismatch"):
        put_blob(state, payload)


def test_schema_fingerprint_cache_invalidates_on_ddl_and_preserves_preopen_guards(tmp_path, monkeypatch):
    state = State(tmp_path / "cache-home")
    reader = State(state.root, read_only=True)
    structure_calls = 0
    real_valid = storage._baseline_structure_valid

    def count_valid(db):
        nonlocal structure_calls
        structure_calls += 1
        return real_valid(db)

    monkeypatch.setattr(storage, "_baseline_structure_valid", count_valid)
    monkeypatch.setattr(storage, "_VERIFIED_SCHEMA_DIGESTS", set())

    with reader.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == storage.SCHEMA_VERSION
    assert structure_calls == 1
    for _ in range(3):
        with reader.connect() as db:
            assert db.execute("SELECT 1").fetchone()[0] == 1
        with state.connect() as db:
            assert db.execute("SELECT 1").fetchone()[0] == 1
    assert structure_calls == 1

    # External DDL tampering changes sqlite_schema fingerprint and fails closed.
    with closing(sqlite3.connect(state.root / "ergora.sqlite3")) as raw, raw:
        raw.execute("DROP INDEX autopilot_event_kind")
    with pytest.raises(ValueError, match=f"Unsupported database schema {storage.SCHEMA_VERSION}"), reader.connect():
        pytest.fail("Tampered schema must bypass cache and fail closed")
    assert structure_calls == 2

    # Warm cache still rejects a symlinked WAL without touching the symlink target.
    warm_state = State(tmp_path / "warm-symlink")
    warm_reader = State(warm_state.root, read_only=True)
    with warm_reader.connect() as db:
        assert db.execute("SELECT 1").fetchone()[0] == 1
    if sys.platform != "win32":
        target_wal = tmp_path / "foreign.wal"
        target_wal.write_bytes(b"foreign-wal")
        wal_path = warm_state.root / "ergora.sqlite3-wal"
        wal_path.unlink(missing_ok=True)
        os.symlink(target_wal, wal_path)
        with pytest.raises(ValueError, match="ordinary file without symlinks"), warm_reader.connect():
            pytest.fail("Warm cache must never open a symlinked WAL")
        assert target_wal.read_bytes() == b"foreign-wal"

    # In-place DB overwrite preserving inode & matching schema_version still fails closed.
    replaced = State(tmp_path / "inplace")
    rep_reader = State(replaced.root, read_only=True)
    with rep_reader.connect() as db:
        assert db.execute("SELECT 1").fetchone()[0] == 1
    bad_db = tmp_path / "bad.sqlite3"
    with closing(sqlite3.connect(bad_db)) as bad, bad:
        bad.execute("CREATE TABLE projects (id TEXT)")
        bad.execute(f"PRAGMA application_id={storage.APPLICATION_ID}")
        bad.execute(f"PRAGMA user_version={storage.SCHEMA_VERSION}")
    (replaced.root / "ergora.sqlite3").write_bytes(bad_db.read_bytes())
    (replaced.root / "ergora.sqlite3-wal").unlink(missing_ok=True)
    with pytest.raises(ValueError, match=f"Unsupported database schema {storage.SCHEMA_VERSION}"), rep_reader.connect():
        pytest.fail("In-place replaced incompatible database must fail closed")


def test_connect_transient_retries_honor_timeout_zero_and_exhaustion(tmp_path, monkeypatch):
    state = State(tmp_path / "retry-home")
    reader = State(state.root, read_only=True)
    sleeps: list[float] = []
    monkeypatch.setattr(storage.time, "sleep", sleeps.append)
    real_inspect = storage.inspect_schema

    for message in ("disk I/O error", "database is locked"):
        attempts = {"count": 0, "fail": 2}

        def flaky(db, msg=message, track=attempts):
            track["count"] += 1
            if track["fail"] > 0:
                track["fail"] -= 1
                raise sqlite3.OperationalError(msg)
            return real_inspect(db)

        monkeypatch.setattr(storage, "inspect_schema", flaky)
        sleeps.clear()
        with reader.connect() as db:
            assert db.execute("SELECT 1").fetchone()[0] == 1
        assert attempts["count"] == 3 and len(sleeps) == 2

        # timeout=0 is strictly non-blocking: 1 attempt, 0 sleeps.
        attempts["count"], attempts["fail"] = 0, 2
        sleeps.clear()
        with pytest.raises(sqlite3.OperationalError, match=message), reader.connect(timeout=0):
            pytest.fail("Zero timeout must not retry")
        assert attempts["count"] == 1 and sleeps == []

        # Exhausted transient failures re-raise after exactly 4 attempts (1 initial + 3 retries).
        attempts["count"], attempts["fail"] = 0, 10
        sleeps.clear()
        with pytest.raises(sqlite3.OperationalError, match=message), reader.connect():
            pytest.fail("Exhausted transient retries must re-raise")
        assert attempts["count"] == 4 and len(sleeps) == 3


def test_make_stop_poll_threshold_throttle_and_prelaunch_check(tmp_path, monkeypatch):
    from ergora.autopilot.coordination import engine
    from ergora.autopilot.state import _store

    fresh = State(tmp_path / "stop-home")
    repo = tmp_path / "stop-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    projects.create(fresh, "demo", repo)
    run = engine.start_run(
        fresh,
        raw_config={"project": "demo", "workflow": "evidence-report", "goal": "Test stop poll"},
        options=engine.StartOptions(auto_advance=False),
    )
    run_dir = _store.run_dir(fresh, run["run_id"])
    real_present = _store.stop_flag_present

    # Deterministic error threshold with interval=0: 3 tolerated, 4th raises, success resets counter, non-transient raises immediately.
    outcome_queue: list[object] = [
        sqlite3.OperationalError("disk I/O error"),
        sqlite3.OperationalError("database is locked"),
        False,
        sqlite3.OperationalError("disk I/O error"),
        sqlite3.OperationalError("disk I/O error"),
        sqlite3.OperationalError("disk I/O error"),
        sqlite3.OperationalError("disk I/O error"),
    ]

    def scripted_present(_dir):
        item = outcome_queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return bool(item)

    with monkeypatch.context() as patch:
        patch.setattr(_store, "stop_flag_present", scripted_present)
        poll_zero = _store.make_stop_poll(run_dir, interval=0.0)
        assert [poll_zero() for _ in range(6)] == [False] * 6
        with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
            poll_zero()
        outcome_queue.append(sqlite3.OperationalError("no such table: autopilot_events"))
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            _store.make_stop_poll(run_dir, interval=0.0)()

    # Throttle holds even after a first-call transient error; callback cancellation & in-process stop bypass throttle immediately.
    now_t = [100.0]
    calls = {"count": 0, "fail_first": True}
    callback_stop = {"flag": False}

    def throttled_present(directory):
        calls["count"] += 1
        if calls["fail_first"]:
            calls["fail_first"] = False
            raise sqlite3.OperationalError("disk I/O error")
        return real_present(directory)

    with monkeypatch.context() as patch:
        patch.setattr(_store.time, "monotonic", lambda: now_t[0])
        patch.setattr(_store, "stop_flag_present", throttled_present)
        poll = _store.make_stop_poll(run_dir, lambda: callback_stop["flag"], interval=0.5)
        assert poll() is False and poll() is False and calls["count"] == 1
        callback_stop["flag"] = True
        assert poll() is True and calls["count"] == 1
        callback_stop["flag"] = False
        now_t[0] += 0.6
        assert poll() is False and calls["count"] == 2
        _store.write_stop_flag(run_dir, run["run_id"], "immediate local stop")
        assert poll() is True and calls["count"] == 3
        # Once latched True, subsequent calls do not re-query SQLite even after the interval elapses.
        now_t[0] += 5.0
        assert poll() is True and calls["count"] == 3

        # fresh() bypasses the cached negative throttle interval for cross-process STOP fences.
        fresh_calls = 0
        external_stop = {"flag": False}

        def external_check() -> bool:
            nonlocal fresh_calls
            fresh_calls += 1
            return external_stop["flag"]

        fenced = _store.make_throttled_poll(external_check, interval=0.5)
        assert fenced() is False and fenced() is False and fresh_calls == 1
        external_stop["flag"] = True
        assert fenced() is False and fresh_calls == 1  # cached within throttle window
        assert fenced.fresh() is True and fresh_calls == 2  # unthrottled submit fence sees cross-process STOP
        assert fenced() is True and fresh_calls == 2  # latched True thereafter
