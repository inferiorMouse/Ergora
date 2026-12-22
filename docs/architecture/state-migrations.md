# Control-plane database migration and rollback

English · [简体中文](../zh-CN/architecture/state-migrations.md) · [Documentation](../README.md)

## Initialization and ownership

`ergora.storage.state.State` owns SQLite initialization and schema checks. The schema version is independent of package, project and workflow versions. Use SQLite 3.37 or newer. Connections enable foreign keys, writers use WAL with `synchronous=FULL`, and domains keep their revision checks inside short `BEGIN IMMEDIATE` transactions.

| Schema | Identity | Application tables | Writer triggers | Opening behavior |
|---|---|---:|---:|---|
| 3 | ERG3 (`0x45524733`) | 18 | 54 | Current. Fresh homes create 18 active tables; existing ERG3 homes carrying the 5 retired issue/writeback tables still open and back up cleanly without migration. |
| 2 | ERG2 (`0x45524732`) | 25 | 75 | Unsupported. Refused fail-fast before inspection, backup, or migration; use a matching schema 2 release to inspect or archive it. |

A new home starts at version 3. A compatible unversioned database with both header IDs zero initializes after backing up any existing schema. Incompatible layouts and unsupported versions (including schema 2 / `ERG2`) fail closed without modifying bytes, WAL files, or locks. Use a matching release to inspect or archive them, then initialize a fresh schema 3 home. A read-only open never migrates. An existing-only writer requires the current schema.

## Backup before initialization

Stop writers, the console and executors. Reconcile in-flight work and take a [complete offline backup](#complete-offline-backup-and-restore) before opening an unversioned home for writing.

1. Under the initialization lock, validate compatible unversioned tables and record SQLite's `data_version`. If existing objects are present, the SQLite backup API captures committed WAL frames in `backups/schema-v0-<id>.sqlite3`. The file is published only after `integrity_check`. Discard incomplete `.part` files.
2. Reserve the writer with `BEGIN IMMEDIATE`. Recheck the schema and refuse concurrent changes. Create any missing schema 3 tables, indexes, and the 54 `ERG3` writer triggers, validate the resulting structure, and commit the DDL, `application_id`, and `user_version = 3` together. Surviving rows, revisions, JSON bytes and file assets stay in place.
3. Databases with unsupported header versions (such as schema 2 / `ERG2`) are rejected before acquiring locks or creating backups; inspect and archive them with a matching older release instead of opening them with this build.

Backup failure prevents migration. A failed transaction rolls back, and SQLite recovers interruptions. Check the reported backup path or absence of a complete backup before retrying. The automatic snapshot covers only SQLite and excludes later changes.

## Complete offline backup and restore

```sh
ergora ops state info
ergora ops state backup DIRECTORY --offline
ergora ops state verify-backup DIRECTORY
# After preserving and moving the existing home out of the way
ergora ops state restore DIRECTORY --offline
```

These commands preserve supported versions (0 and 3) and refuse unsupported schemas such as version 2 (`ERG2`) before backup or migration. Global `--home` selects the home explicitly. Otherwise Ergora uses `ERGORA_HOME` or the platform user-data directory. Verification works without the original home. The next normal writable open evaluates a restored unversioned database for initialization.

`ergora.operations.backups` requires a new destination outside the home. It stages a standalone database and ordinary files, including run outputs and previous snapshots. Database sidecars and the root `.schema.lock` are excluded. Symlinks, Windows junctions or reparse points and special files are rejected. Source inventories are compared before and after copying. Keep writers stopped throughout because SQLite and file copies share no transaction.

The private backup contains `data/` and `manifest.json` (version 1, `state-backup.json`). The manifest records the original home, platform, schema, creation time, empty directories and file sizes, modes and SHA-256 hashes. Its original bytes identify the backup. Verification checks the inventory, SQLite integrity, foreign keys, schema identity, Skill trees including executable bits, and source snapshots. Artifact payloads below 65,536 bytes live in `artifact_blobs`. Larger payloads use `blobs/<first two hex digits>/<digest>`. Reads and staged restores check size and digest.

Restore requires the same platform and an absent target at the original absolute path. It verifies the backup, stages it beside the target, checks the manifest and assets again, then publishes. Keep interrupted staging directories separate from completed backups. Save business repositories, credentials, external training and evaluation state separately with the [joint backup guide](../operations/backup-recovery.md). Check trusted paths and outstanding tasks before resuming work.

## Old-program access and rollback

Each table has INSERT, UPDATE and DELETE triggers requiring the correct `ergora_writer_schema_version()` token. Even a previously opened version 2 connection cannot write to migrated tables. This protects database writes only. Stop old processes to prevent file writes and external submissions.

For rollback, stop all processes, preserve a complete backup of the current home, move it aside, restore the pre-upgrade home and use the matching binary. A source revert cannot recover data. Never lower the header version, remove triggers or rewrite original paths and digests to simulate a downgrade.
