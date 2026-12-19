"""Durable local state shared by the CLI and control plane."""

import errno
import hashlib
import json
import os
import sqlite3
import stat
import struct
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, TypeVar

_T = TypeVar("_T")

_CONNECTION_LOCK = threading.Lock()
_ACTIVE_CONNECTIONS: dict[Path, int] = {}
_VERIFIED_SCHEMA_DIGESTS: set[str] = set()
_MAX_VERIFIED_SCHEMA_DIGESTS = 32
_TRANSIENT_RETRY_DELAYS = (0.025, 0.05, 0.1)
_SQLITE_IOERR = getattr(sqlite3, "SQLITE_IOERR", 10)
_SQLITE_BUSY = getattr(sqlite3, "SQLITE_BUSY", 5)
_SQLITE_LOCKED = getattr(sqlite3, "SQLITE_LOCKED", 6)

_TABLES = {
    "autopilot_runs": """(run_id TEXT PRIMARY KEY, project TEXT NOT NULL, status TEXT NOT NULL,
        owner_epoch TEXT, fencing_epoch INTEGER NOT NULL DEFAULT 1, document TEXT NOT NULL,
        admission_bindings TEXT, timeout_policy TEXT, updated_at TEXT NOT NULL) STRICT""",
    "autopilot_events": """(run_id TEXT NOT NULL, seq INTEGER NOT NULL, event TEXT NOT NULL,
        timestamp TEXT NOT NULL, document TEXT NOT NULL, PRIMARY KEY(run_id, seq),
        FOREIGN KEY(run_id) REFERENCES autopilot_runs(run_id) ON DELETE CASCADE) STRICT""",
    "external_operations": """(op_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, leaf_path TEXT NOT NULL,
        attempt_id TEXT NOT NULL, operation_key TEXT NOT NULL UNIQUE, request_digest TEXT NOT NULL,
        provider TEXT NOT NULL, state TEXT NOT NULL, external_handle TEXT, owner_epoch TEXT,
        fencing_epoch INTEGER NOT NULL DEFAULT 0, result_document TEXT, created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL, FOREIGN KEY(run_id) REFERENCES autopilot_runs(run_id) ON DELETE CASCADE) STRICT""",
    "artifact_blobs": """(sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL, media_type TEXT NOT NULL,
        inline_blob BLOB, cas_relpath TEXT, created_at TEXT NOT NULL) STRICT""",
    "projects": "(id TEXT PRIMARY KEY, document TEXT NOT NULL)",
    "agent_runs": "(id TEXT PRIMARY KEY, project TEXT NOT NULL, document TEXT NOT NULL)",
    "memories": "(project TEXT, id TEXT, revision INTEGER, document TEXT NOT NULL, PRIMARY KEY(project, id, revision))",
    "skill_versions": "(project TEXT, digest TEXT, document TEXT, PRIMARY KEY(project,digest))",
    "skill_heads": "(project TEXT, name TEXT, digest TEXT, revision INTEGER, PRIMARY KEY(project,name))",
    "skill_events": "(project TEXT, name TEXT, document TEXT)",
    "evaluation_suites": "(project TEXT, digest TEXT, document TEXT, PRIMARY KEY(project,digest))",
    "evaluations": "(id TEXT PRIMARY KEY, project TEXT, document TEXT)",
    "optimizations": "(id TEXT PRIMARY KEY, project TEXT, document TEXT)",
    "research_runs": "(id TEXT PRIMARY KEY,project TEXT,cancel INTEGER,document TEXT)",
    "source_snapshots": "(project TEXT,url TEXT,sha TEXT,document TEXT,PRIMARY KEY(project,url,sha))",
    "source_heads": "(project TEXT,url TEXT,sha TEXT,PRIMARY KEY(project,url))",
    "research_proposals": "(id TEXT PRIMARY KEY,project TEXT,document TEXT)",
    "drafts": "(project TEXT,id TEXT,document TEXT,PRIMARY KEY(project,id))",
    "issue_snapshots": "(project TEXT NOT NULL, sha TEXT NOT NULL, first_observed_at TEXT NOT NULL, document TEXT NOT NULL, PRIMARY KEY(project,sha))",
    "issue_task_links": "(project TEXT NOT NULL, snapshot TEXT NOT NULL, task_id TEXT NOT NULL, creation_sha TEXT NOT NULL, sha TEXT NOT NULL, document TEXT NOT NULL, PRIMARY KEY(project,snapshot,task_id,creation_sha), UNIQUE(project,sha))",
    "issue_writebacks": "(project TEXT NOT NULL, sha TEXT NOT NULL, scope TEXT NOT NULL, document TEXT NOT NULL, attempt TEXT, result TEXT, PRIMARY KEY(project,sha), UNIQUE(project,scope))",
    "issue_writeback_observations": "(project TEXT NOT NULL, write_sha TEXT NOT NULL, sha TEXT NOT NULL, document TEXT NOT NULL, PRIMARY KEY(project,write_sha,sha))",
    "candidate_review_links": "(project TEXT NOT NULL, scope TEXT NOT NULL, sha TEXT NOT NULL, document TEXT NOT NULL, PRIMARY KEY(project,scope), UNIQUE(project,sha))",
}
_V2_ONLY = {
    "memory_mirrors": "(project TEXT, endpoint TEXT, id TEXT, revision INTEGER, binding TEXT NOT NULL, PRIMARY KEY(project, endpoint, id))",
    "kernel_runs": "(id TEXT PRIMARY KEY, project TEXT, document TEXT)",
}
SCHEMA_VERSION = 3
APPLICATION_ID = 0x45524733  # ASCII 'ERG3', also the connection's writer token
_V2_HEADER = (2, 0x45524732)
_V2_UPGRADE_MESSAGE = "Schema 2 requires an upgrade. Stop writers, back up the home and open it with writable State."
_READABLE_HEADERS = frozenset({_V2_HEADER, (SCHEMA_VERSION, APPLICATION_ID)})
SUPPORTED_HEADERS = _READABLE_HEADERS | {(0, 0)}
_PROCESS_START = time.time_ns()
_PROCESS_DOMAIN = uuid.uuid4().hex


def owner_epoch() -> tuple[int, int, str]:
    """Identify this process across PID reuse, fork and reboot."""
    try:
        fields = Path("/proc/self/stat").read_bytes().rsplit(b") ", 1)[1].split()
        return os.getpid(), int(fields[19]), Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except (OSError, IndexError, ValueError):
        return os.getpid(), _PROCESS_START, _PROCESS_DOMAIN


def open_database(path: Path | str, *, uri: bool = False, timeout: float = 15, writable: bool = False):
    db = sqlite3.connect(path, uri=uri, timeout=timeout, isolation_level=None)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        if writable and db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise ValueError("State database requires WAL support")
        db.execute("PRAGMA synchronous=FULL")
        return db
    except BaseException:
        db.close()
        raise


def _expected_columns() -> dict[str, list[tuple]]:
    with closing(open_database(":memory:")) as expected:
        columns = {}
        for table, declaration in (_TABLES | _V2_ONLY).items():
            expected.execute(f'CREATE TABLE "{table}" {declaration}')
            columns[table] = expected.execute(f'PRAGMA table_xinfo("{table}")').fetchall()
        return columns


_EXPECTED_COLUMNS = _expected_columns()


def unsupported_schema_message(version: int) -> str:
    return (
        f"Unsupported database schema {version}; this Ergora supports consolidated schema "
        f"{SCHEMA_VERSION}. Keep or back up the existing home directory and initialize a fresh home"
    )


def _open_regular_readonly(path: Path) -> BinaryIO | None:
    if os.name == "nt":
        try:
            details = path.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(details.st_mode) or not stat.S_ISREG(details.st_mode):
            raise ValueError(f"State database path must be an ordinary file without symlinks: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(f"State database path must be an ordinary file without symlinks: {path}") from error
        raise
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"State database path must be an ordinary file: {path}")
        return os.fdopen(descriptor, "rb")
    except Exception:
        os.close(descriptor)
        raise


def _wal_checksum(data: bytes, s0: int, s1: int, *, big_endian: bool) -> tuple[int, int]:
    fmt = ">2I" if big_endian else "<2I"
    for x0, x1 in struct.iter_unpack(fmt, data):
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1


def _parse_wal_header(wal_header: bytes, page_size: int) -> tuple[bool, int, int, int, int] | None:
    if len(wal_header) < 32:
        return None
    magic, fmt, wal_ps, _ckpt, salt1, salt2, hdr_c1, hdr_c2 = struct.unpack(">8I", wal_header)
    if magic not in (0x377F0682, 0x377F0683) or fmt != 3007000 or wal_ps != page_size:
        return None
    big_endian = magic == 0x377F0683
    s0, s1 = _wal_checksum(wal_header[:24], 0, 0, big_endian=big_endian)
    return (big_endian, salt1, salt2, s0, s1) if (s0, s1) == (hdr_c1, hdr_c2) else None


def _wal_page1_header(wal_path: Path, page_size: int) -> bytes | None:
    stream = _open_regular_readonly(wal_path)
    if stream is None:
        return None
    with stream:
        parsed = _parse_wal_header(stream.read(32), page_size)
        if parsed is None:
            return None
        big_endian, salt1, salt2, s0, s1 = parsed
        pending: bytes | None = None
        committed: bytes | None = None
        frame_bytes = 24 + page_size
        while len(frame := stream.read(frame_bytes)) == frame_bytes:
            pgno, db_size, f_salt1, f_salt2, f_c1, f_c2 = struct.unpack(">6I", frame[:24])
            if pgno == 0 or (f_salt1, f_salt2) != (salt1, salt2):
                break
            s0, s1 = _wal_checksum(frame[:8], s0, s1, big_endian=big_endian)
            s0, s1 = _wal_checksum(frame[24:], s0, s1, big_endian=big_endian)
            if (s0, s1) != (f_c1, f_c2):
                break
            if pgno == 1:
                pending = frame[24:124]
            if db_size > 0 and pending is not None:
                committed = pending
        return committed


def _db_key(database: Path) -> Path:
    return database.parent.resolve() / database.name


def is_transient_sqlite_error(error: sqlite3.OperationalError, *, allow_locked: bool = True) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if isinstance(code, int):
        primary = code & 0xFF
        if primary == _SQLITE_IOERR:
            return True
        if allow_locked and primary in (_SQLITE_BUSY, _SQLITE_LOCKED):
            return True
    message = str(error).lower()
    if "disk i/o error" in message:
        return True
    return allow_locked and ("database is locked" in message or "database is busy" in message)


def _release_active(key: Path) -> None:
    with _CONNECTION_LOCK:
        remaining = _ACTIVE_CONNECTIONS.get(key, 0) - 1
        if remaining > 0:
            _ACTIVE_CONNECTIONS[key] = remaining
        else:
            _ACTIVE_CONNECTIONS.pop(key, None)


def _peek_header_ids_unlocked(database: Path) -> tuple[int, int, bool] | None:
    stream = _open_regular_readonly(database)
    if stream is None:
        return None
    with stream:
        size = os.fstat(stream.fileno()).st_size
        if size == 0:
            return (0, 0, False)
        if size < 100:
            return None
        header = stream.read(100)
    if len(header) < 100 or header[:16] != b"SQLite format 3\x00":
        return None
    raw_page_size = struct.unpack(">H", header[16:18])[0]
    page_size = 65536 if raw_page_size == 1 else raw_page_size
    if page_size < 512 or (page_size & (page_size - 1)) != 0:
        return None
    is_wal = header[18:20] == b"\x02\x02"
    wal_page1 = _wal_page1_header(database.with_name(database.name + "-wal"), page_size) if is_wal else None
    effective = wal_page1 if wal_page1 is not None and wal_page1[:16] == b"SQLite format 3\x00" else header
    user_version = struct.unpack(">i", effective[60:64])[0]
    app_id = struct.unpack(">i", effective[68:72])[0]
    return (user_version, app_id, is_wal)


def peek_header_ids(database: Path) -> tuple[int, int, bool] | None:
    """Read (user_version, application_id, is_wal) without opening SQLite or touching sidecars."""
    key = _db_key(database)
    with _CONNECTION_LOCK:
        if _ACTIVE_CONNECTIONS.get(key, 0) > 0:
            return None
        return _peek_header_ids_unlocked(database)


@contextmanager
def tracked_connection(
    database: Path,
    opener: Callable[[], sqlite3.Connection],
    *,
    precheck: bool = False, read_only: bool = False,
):
    """Avoid closing raw FDs on a database while this process holds SQLite POSIX locks."""
    key = _db_key(database)
    with _CONNECTION_LOCK:
        if _ACTIVE_CONNECTIONS.get(key, 0) == 0 and precheck:
            header = _peek_header_ids_unlocked(database)
            if header is not None and header[:2] == _V2_HEADER and not read_only:
                raise ValueError(_V2_UPGRADE_MESSAGE)
            if header is not None and header[:2] not in _READABLE_HEADERS:
                raise ValueError(unsupported_schema_message(header[0]))
        _ACTIVE_CONNECTIONS[key] = _ACTIVE_CONNECTIONS.get(key, 0) + 1
    try:
        with closing(opener()) as db:
            yield db
    finally:
        _release_active(key)


def _writer_fences(tables: dict[str, str], token: int) -> dict[str, str]:
    fences = {}
    for table in tables:
        for operation in ("INSERT", "UPDATE", "DELETE"):
            name = f"ergora_writer_{table}_{operation.lower()}"
            fences[name] = f'''CREATE TRIGGER "{name}"
            BEFORE {operation} ON "{table}"
            WHEN ergora_writer_schema_version() IS NOT {token}
            BEGIN SELECT RAISE(ABORT, 'Incompatible Ergora writer; upgrade before writing'); END'''
    return fences


_EXPECTED_TRIGGERS = _writer_fences(_TABLES, APPLICATION_ID)
_V2_TRIGGERS = _writer_fences(_TABLES | _V2_ONLY, _V2_HEADER[1])


def _baseline_structure_valid(db: sqlite3.Connection, *, v2: bool = False) -> bool:
    definitions = dict(db.execute("SELECT name, sql FROM sqlite_schema WHERE type='table'"))
    if not v2 and definitions.keys() & _V2_ONLY.keys():
        return False
    tables = _TABLES | _V2_ONLY if v2 else _TABLES
    for table, declaration in tables.items():
        expected = _EXPECTED_COLUMNS[table]
        if declaration.endswith(" STRICT") and definitions.get(table) != f'CREATE TABLE "{table}" {declaration}':
            return False
        if [tuple(row) for row in db.execute(f'PRAGMA table_xinfo("{table}")')] != expected:
            return False
    index = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='issue_task_links_target' AND tbl_name='issue_task_links'"
    ).fetchone()
    if index is None:
        return False
    triggers = {
        row[0]: (row[1] or "")
        for row in db.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name GLOB 'ergora_writer_*'")
    }
    return triggers == (_V2_TRIGGERS if v2 else _EXPECTED_TRIGGERS)


def _schema_fingerprint(db: sqlite3.Connection) -> str:
    rows = db.execute(
        "SELECT type, name, sql FROM sqlite_schema WHERE type IN ('table', 'index', 'trigger') ORDER BY type, name"
    ).fetchall()
    payload = json.dumps([[row[0], row[1], row[2] or ""] for row in rows], separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def inspect_schema(db: sqlite3.Connection) -> tuple[str, int, int]:
    """Return ('current' | 'upgradeable' | 'uninitialized' | 'unsupported', user_version, application_id)."""
    version = db.execute("PRAGMA user_version").fetchone()[0]
    app_id = db.execute("PRAGMA application_id").fetchone()[0]
    if version == 0 and app_id == 0:
        return ("uninitialized", 0, 0)
    if (version, app_id) == _V2_HEADER and _baseline_structure_valid(db, v2=True):
        return ("upgradeable", version, app_id)
    if version != SCHEMA_VERSION or app_id != APPLICATION_ID:
        return ("unsupported", version, app_id)
    digest = _schema_fingerprint(db)
    with _CONNECTION_LOCK:
        if digest in _VERIFIED_SCHEMA_DIGESTS:
            return ("current", version, app_id)
    if not _baseline_structure_valid(db):
        return ("unsupported", version, app_id)
    with _CONNECTION_LOCK:
        if len(_VERIFIED_SCHEMA_DIGESTS) >= _MAX_VERIFIED_SCHEMA_DIGESTS:
            _VERIFIED_SCHEMA_DIGESTS.clear()
        _VERIFIED_SCHEMA_DIGESTS.add(digest)
    return ("current", version, app_id)


def _init_schema(db: sqlite3.Connection) -> None:
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name GLOB 'ergora_writer_*' LIMIT 1").fetchone():
        raise ValueError("Unsupported existing writer triggers; original data was not rewritten")
    for table, declaration in _TABLES.items():
        columns = [tuple(row) for row in db.execute(f'PRAGMA table_xinfo("{table}")')]
        if columns and columns != _EXPECTED_COLUMNS[table]:
            raise ValueError(f"Unsupported table layout: {table}; original data was not rewritten")
        db.execute(f'CREATE TABLE IF NOT EXISTS "{table}" {declaration}')
    for sql in _EXPECTED_TRIGGERS.values():
        db.execute(sql)
    db.execute("CREATE INDEX IF NOT EXISTS issue_task_links_target ON issue_task_links(project,task_id,sha)")
    db.execute("CREATE INDEX IF NOT EXISTS autopilot_event_kind ON autopilot_events(run_id,event,seq)")
    if not _baseline_structure_valid(db):
        raise ValueError("Unsupported state table constraints")


def _migrate_v2(db: sqlite3.Connection) -> None:
    # Hold the writer reservation across both checks and all DDL.
    for table in _V2_ONLY:
        if db.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone():
            raise ValueError(
                f"Cannot upgrade nonempty {table}. Keep the backup and use the schema 2 release "
                "to inspect and archive the records before retrying with empty tables."
            )
    for table in _V2_ONLY:
        db.execute(f'DROP TABLE "{table}"')  # SQLite drops its three writer triggers too.
    # A v2 connection may already be open. Fence it on every surviving table.
    for name, sql in _EXPECTED_TRIGGERS.items():
        db.execute(f'DROP TRIGGER "{name}"')
        db.execute(sql)
    if not _baseline_structure_valid(db) or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Invalid database after schema 2 upgrade")


def _backup_before_init(root: Path, version: int) -> Path:
    directory = root / "backups"
    directory.mkdir(exist_ok=True, mode=0o700)
    backup = directory / f"schema-v{version}-{uuid.uuid4().hex}.sqlite3"
    staging = backup.with_suffix(".sqlite3.part")
    complete = False
    try:
        # The initializer checks data_version again after reserving the writer.
        uri = (root / "ergora.sqlite3").as_uri() + "?mode=ro"
        with closing(open_database(uri, uri=True)) as source, closing(open_database(staging, writable=True)) as target:
            source.backup(target)
            if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Pre-migration database backup failed its integrity check")
        staging.chmod(0o600)
        staging.replace(backup)
        if hasattr(os, "O_DIRECTORY"):
            dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        complete = True
    finally:
        if not complete:
            staging.unlink(missing_ok=True)
    return backup


@contextmanager
def file_lock(path: Path, *, blocking: bool = True, timeout: float | None = None):
    """Cross-process mutex; keep the file open for the whole remote operation."""
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    stream = path.open("a+b") if os.name == "nt" else os.fdopen(os.open(path, flags, 0o600), "a+b")
    with stream as lock:
        if os.name == "nt":
            import msvcrt
            # Byte-range locks may extend beyond EOF; never rewrite a locked byte.
            deadline = None if timeout is None else time.monotonic() + timeout
            while True:
                lock.seek(0)
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if not blocking or (deadline is not None and time.monotonic() >= deadline):
                        raise BlockingIOError("File is locked by another operation") from error
                    time.sleep(.05)
            try:
                yield lock
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            if blocking and timeout is not None:
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(.05)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            yield lock


def now() -> str:
    return datetime.now(UTC).isoformat()


def resolve_home(root: Path | None = None) -> Path:
    location = root or os.environ.get("ERGORA_HOME")
    if location is None:
        if os.name == "nt":
            variable, user_directory, app_directory = "LOCALAPPDATA", "AppData/Local", "Ergora/data"
        else:
            variable, user_directory, app_directory = "XDG_DATA_HOME", ".local/share", "ergora"
        configured_data = os.environ.get(variable)
        data_root = Path(configured_data) if configured_data is not None else Path.home() / user_directory
        location = data_root / app_directory
    return Path(location).expanduser().resolve()


class InspectionChangedError(ValueError):
    """A writer invalidated an immutable SQLite read."""


class WalWithoutShmError(ValueError):
    """A non-empty WAL exists without its shared-memory index."""


def _quiet_database(database: Path):
    info = database.stat()
    wal = database.with_name(database.name + "-wal")
    try:
        wal_info = wal.stat()
    except FileNotFoundError:
        wal_info = None
    # An empty WAL has no committed frames. Check its identity again after the read.
    if wal_info and wal_info.st_size:
        if not database.with_name(database.name + "-shm").is_file():
            raise WalWithoutShmError("Cannot inspect a WAL without its shared index")
        return None
    if database.with_name(database.name + "-journal").exists():
        raise ValueError("Pending SQLite recovery")
    wal_stamp = (wal_info.st_ino, wal_info.st_mtime_ns, wal_info.st_ctime_ns) if wal_info else None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, wal_stamp


def _check_inspection(database: Path, quiet, error: sqlite3.DatabaseError | None = None) -> None:
    if quiet is not None and quiet != _quiet_database(database):
        raise InspectionChangedError("Database changed during read-only inspection") from error


class State:
    def __init__(self, root: Path | None = None, *, read_only: bool = False, existing_only: bool = False):
        self.root = resolve_home(root)
        self._read_only = read_only
        self._existing_only = read_only or existing_only
        if self._existing_only:
            if not (self.root / "ergora.sqlite3").is_file():
                raise ValueError("No existing Ergora state database in the selected home")
            return
        if self._precheck_existing():
            return
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        database = self.root / "ergora.sqlite3"
        with file_lock(self.root / ".schema.lock"), tracked_connection(database, self._open) as db:
            status, version, _ = inspect_schema(db)
            if status == "current":
                return
            if status not in ("uninitialized", "upgradeable"):
                raise ValueError(unsupported_schema_message(version))
            backup = None
            try:
                observed = db.execute("PRAGMA data_version").fetchone()[0]
                if status == "upgradeable" or db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                    backup = _backup_before_init(self.root, version)
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute("PRAGMA data_version").fetchone()[0] != observed:
                        raise ValueError("Database changed during initialization backup")
                    if inspect_schema(db)[0] != status:
                        raise ValueError("Database schema changed before migration")
                    if status == "upgradeable":
                        _migrate_v2(db)
                    else:
                        _init_schema(db)
                    db.execute(f"PRAGMA application_id={APPLICATION_ID}")
                    db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            except (OSError, sqlite3.Error, ValueError) as error:
                detail = f"Pre-migration DB backup: {backup}" if backup and backup.exists() else "No complete pre-migration DB backup was created"
                raise ValueError(f"State migration failed; database transaction rolled back. {detail}. {error}") from error

    @property
    def read_only(self) -> bool:
        return self._read_only

    def _precheck_existing(self) -> bool:
        """Fail closed before acquiring locks or opening SQLite when an existing DB is unsupported."""
        database = self.root / "ergora.sqlite3"
        key = _db_key(database)
        with _CONNECTION_LOCK:
            if _ACTIVE_CONNECTIONS.get(key, 0) > 0:
                return False
            header = _peek_header_ids_unlocked(database)
            if header is None or header[:2] in ((0, 0), _V2_HEADER):
                return False
            if header[:2] != (SCHEMA_VERSION, APPLICATION_ID):
                raise ValueError(unsupported_schema_message(header[0]))
            if not header[2] or os.path.lexists(self.root / "ergora.sqlite3-journal"):
                return False
            _ACTIVE_CONNECTIONS[key] = 1
        try:
            uri = database.as_uri() + "?mode=ro"
            with closing(open_database(uri, uri=True)) as db:
                status, version, _ = inspect_schema(db)
        finally:
            _release_active(key)
        if status == "current":
            return True
        raise ValueError(unsupported_schema_message(version))

    def _open(self, *, timeout: float = 15) -> sqlite3.Connection:
        database = self.root / "ergora.sqlite3"
        if self._existing_only:
            mode = "ro" if self._read_only else "rw"
            db = open_database(database.as_uri() + "?mode=" + mode, timeout=timeout, uri=True, writable=not self._read_only)
        else:
            db = open_database(database, timeout=timeout, writable=True)
        db.row_factory = sqlite3.Row
        if not self._read_only:
            db.create_function("ergora_writer_schema_version", 0, lambda: APPLICATION_ID, deterministic=True)
        return db

    @contextmanager
    def connect(self, *, timeout=None, allow_quiet: bool = True):
        database = self.root / "ergora.sqlite3"
        base_timeout = 15.0 if timeout is None else float(timeout)
        deadline = time.monotonic() + max(0.0, base_timeout)
        with ExitStack() as stack:
            quiet = None

            def open_checked():
                nonlocal quiet
                # tracked_connection must check the original schema and file types before selecting WAL mode.
                quiet = _quiet_database(database) if self._read_only and allow_quiet else None
                if quiet is not None:
                    return self._open_quiet()
                return self._open() if timeout is None and attempt == 0 else self._open(timeout=remaining)

            attempt = 0
            while True:
                remaining = 0.0 if base_timeout <= 0 else max(0.0, deadline - time.monotonic())
                try:
                    db = stack.enter_context(tracked_connection(database, open_checked, precheck=True, read_only=self._read_only))
                    status, version, _ = inspect_schema(db)
                    break
                except sqlite3.DatabaseError as error:
                    _check_inspection(database, quiet, error)
                    stack.close()
                    left = deadline - time.monotonic()
                    if (
                        not isinstance(error, sqlite3.OperationalError)
                        or base_timeout <= 0
                        or attempt >= len(_TRANSIENT_RETRY_DELAYS)
                        or left <= 0
                        or not is_transient_sqlite_error(error, allow_locked=True)
                    ):
                        raise
                    time.sleep(min(_TRANSIENT_RETRY_DELAYS[attempt], left))
                    attempt += 1
            if status == "upgradeable" and not self._read_only:
                raise ValueError(_V2_UPGRADE_MESSAGE)
            if status not in ("current", "upgradeable"):
                raise ValueError(unsupported_schema_message(version))
            try:
                with db:
                    yield db
            except sqlite3.DatabaseError as error:
                _check_inspection(database, quiet, error)
                raise
            _check_inspection(database, quiet)

    def _open_quiet(self):
        # SQLite mode=ro alone publishes empty WAL/SHM files even with no writer.
        uri = (self.root / "ergora.sqlite3").as_uri() + "?mode=ro&immutable=1"
        db = open_database(uri, uri=True, timeout=0)
        db.row_factory = sqlite3.Row
        return db

    def read_query(self, reader: Callable[[sqlite3.Connection], _T], *, timeout=None) -> _T:
        delays = (0.01, 0.025, 0.05)
        attempt = 0
        while True:
            try:
                with (self.connect() if timeout is None else self.connect(timeout=timeout)) as db:
                    return reader(db)
            except WalWithoutShmError:
                # Wait for writer teardown without rebuilding an orphaned WAL index in place.
                if attempt >= len(delays):
                    raise
                time.sleep(delays[attempt])
                attempt += 1
            except InspectionChangedError:
                live = self.connect(allow_quiet=False) if timeout is None else self.connect(timeout=timeout, allow_quiet=False)
                with live as db:
                    return reader(db)

    @contextmanager
    def transaction(self, *, timeout=None):
        """Reserve the writer for a short unit of work. Never wait for external effects here."""
        if self._read_only:
            raise ValueError("Cannot start a write transaction on read-only state")
        with self.connect(timeout=timeout) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def project(self, project_id: str) -> dict:
        row = self.read_query(lambda db: db.execute("SELECT document FROM projects WHERE id=?", (project_id,)).fetchone())
        if row is None:
            raise ValueError(f"Unknown project: {project_id}")
        return json.loads(row[0])
