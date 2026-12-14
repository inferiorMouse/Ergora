# Control-plane database migration and rollback

English · [简体中文](../zh-CN/architecture/state-migrations.md) · [Documentation](../README.md)

`ergora.storage.state.State` owns local SQLite baseline initialization and connection validation; domain modules continue to own queries, revision conflicts and transactions. The database schema version is managed separately from the Python package version, project JSON version and formal workflow contract version.

## Initialization and ownership

The current database schema is **2**, initialized by the single baseline schema initializer in `storage/state.py`. The current database has 25 application tables; INSERT/UPDATE/DELETE on known tables are protected by 75 writer-fence triggers.

|Schema version|Contents|Application tables|
|---|---|---|
|2|Initialize all 25 application tables (`projects`, `agent_runs`, `memories`, `memory_mirrors`, `skill_*`, `evaluation_*`, `optimizations`, `research_*`, `source_*`, `drafts`, `kernel_runs`, `issue_*`, `candidate_review_links`, `autopilot_runs`, `autopilot_events`, `external_operations`, `artifact_blobs`), the linked-target index, and 75 writer-fence triggers|25|

Existing rows, JSON bytes, original SQL semantics and extra user objects are preserved on compatible unversioned (`user_version: 0`) databases that match the expected column layouts; databases with mismatched layouts or unsupported schema versions are refused without rewriting existing data. A current-version database is not re-initialized and produces no additional backup. Application-table and trigger counts exclude extra user objects.

Use SQLite 3.37 or newer for `STRICT` tables. Every connection enables foreign keys. Writable connections use WAL with `synchronous=FULL` and short, explicit `BEGIN IMMEDIATE` transactions. Readers using `mode=ro` see committed WAL frames. Keep the original application and complete home together before switching baselines. Start with a fresh home. Earlier run directories are never imported.

`artifact_blobs` uses SHA-256 keys. Payloads smaller than 65,536 bytes live in the row. At or above that size the writer publishes and syncs `blobs/<first two hex digits>/<digest>` before committing its reference. Reads and staged restores check the size and digest. Backup verification also runs `integrity_check` and `foreign_key_check`.

```mermaid
flowchart TD
  Open[open persistent State] --> Lock[cross-process initialization lock]
  Lock --> Version{database version}
  Version -->|current version| Ready[connection checks version and registers writer function]
  Version -->|unsupported version| Stop[explicit refusal, use compatible release]
  Version -->|uninitialized schema 0| Backup[back up and verify original database]
  Backup --> Tx[BEGIN IMMEDIATE and check data_version]
  Tx --> DDL[initialize baseline tables and writer fences, set ERG2 and version 2]
  DDL --> Commit[commit in same transaction]
  Commit --> Ready
  Backup -->|failure| Rollback[rollback; do not continue upgrade]
  DDL -->|failure or interruption| Rollback
```

DDL runs only during storage initialization. Issues, memory, Skills, evaluation, optimization, research, drafts and kernel do not CREATE TABLE themselves; no ORM or generic record wrapper is added. New code checks the version on every connection; an existing State instance cannot ignore an unsupported version that appears later. Reading/comparing/writing revision remains inside each domain's BEGIN IMMEDIATE transaction; the initialization lock does not replace it.

## Backup before upgrading

First stop CLI work, the console, research runs and optional executors, and reconcile external work in flight; then back up the entire persistent home. SQLite and local assets, business repositories, the full reference distribution / Temporal / MLflow state each need their respective backups. A directory copy while files are changing cannot be called a consistent recovery point.

Initializing a nonempty unversioned database creates `schema-v0-<random-id>.sqlite3` under the home's `backups/`. One open saves just one original database snapshot. A read-only connection captures the original database, including committed WAL data, with the SQLite backup API. The temporary `.part` file becomes final after `integrity_check`. Initialization then reserves the writer and rejects changes detected by `data_version`. Initialization does not start if backup fails, and never rewrites existing rows or file assets.

This automatic file covers only the database, excluding Skills, source snapshots, run outputs and external services. It is a database recovery point from before the upgrade; data added after the upgrade does not automatically appear in this old snapshot. Complete offline asset backup and verification are a separate recovery process and cannot be replaced by one `.sqlite3` file.

Migration steps and user_version commit in the same explicit transaction; interruptions rely on SQLite journal recovery. Failure messages include the completed database backup path or explicitly state that no complete backup exists; do not use leftover `.part` files. Preserve the failure reason, confirm disk and original-database availability, then reopen with a compatible program; do not delete unknown state to present an upgrade as successful.

## Complete offline backup and restore

`ergora ops state info` reads the version without creating/upgrading the database. `state backup DIRECTORY --offline` operates on raw SQLite and can be used before a schema 0 upgrade; `state verify-backup DIRECTORY` does not require the original home to still exist. Commands default to ERGORA_HOME / the platform user-data directory; global `--home` explicitly selects the target, using the same location resolution as normal State.

`ergora.operations.backups` owns the following process; CLI only parses arguments and outputs results:

```mermaid
flowchart LR
  Offline[stop writes and external work] --> Lock[initialization lock and read-only data_version check]
  Lock --> Snapshot[DB backup API + ordinary-file copies]
  Snapshot --> Verify[manifest / SQLite / Skill / source-identity verification]
  Verify --> Publish[publish new backup directory]
  Publish --> Stage[stage restore when original home is absent]
  Stage --> Recheck[recheck manifest and assets]
  Recheck --> Restore[publish to original home]
```

A backup is a directory containing `manifest.json` and `data/`, with root permissions created as a user-private directory. The manifest uses `state-backup.json` / Draft 2020-12, with a strictly integer version 1; it records original home, platform, database schema, creation time, every file's size / SHA-256 / mode, and empty directories. The SHA of the manifest's original UTF-8 bytes is returned as the snapshot identity; it does not change old evaluation, Skill or formal-contract digests.

The control-plane database uses the SQLite backup API to obtain committed data, including WAL; the snapshot becomes a standalone database without rewriting the original database's domain rows or JSON content. Control-plane database sidecars and `.schema.lock` at the root are not copied separately. Other regular files, subdirectories, run outputs and existing migration snapshots are saved according to the file inventory; symlinks, Windows junction / reparse points and special files in data assets are explicitly rejected, with checks before descending into subdirectories. The backup target must be a new path outside home, to avoid recursively including the snapshot in itself.

Compare source-file inventories before and after copying, check copied contents, then verify the staged backup. SQLite checks integrity, baseline application identity and schema version; Skill directories reuse the original digest_tree (including executable bits), and source-text SHAs must match database source_snapshots; the issue and writeback domains verify all snapshot, task-link, writeback, observation and review-link records, content digests, SQL columns and references on consolidated schema 2 (uninitialized `user_version: 0` databases without tables can still be verified offline). Additions, modifications, missing or extra files/directories, mode changes and inconsistent domain identities are all rejected; copying failures do not publish incomplete targets. All these checks still assume writers have stopped; they do not provide an online transaction guarantee across files.

Restore first verifies the backup, then stages a copy in the target's parent directory and rechecks manifest identity and contents before publishing to the original home. It requires the same platform, original absolute home and an absent target; it does not automatically relocate or overwrite existing data. Users should first move the existing home elsewhere in persistent storage to preserve it. Restoring a database preserves its original version; an uninitialized `user_version: 0` database initializes to baseline schema 2 only when `State` formally opens it, whereas unsupported legacy baselines are refused without modifying the restored files. `state info`, backup and package verification do not themselves modify it. Interrupted staging may leave a temporary directory; do not treat it as a completed backup or home.

The manifest covers local files in the control-plane home; it does not mean that business repositories, model authentication, external evaluators, Temporal / MLflow, reference runtime state or remote ReMe have been restored. After restore, still check their paths, trusted files and tasks in flight; do not let runtime-state rows trigger automatic resubmission. The ReMe projection uses the existing explicit rebuild without changing canonical memory.

## Old-program access and rollback

Unversioned writers that do not check `user_version` cannot be stopped by setting the version alone. Schema initialization sets `PRAGMA application_id` (`0x45524732`) alongside `user_version = 2` and creates INSERT/UPDATE/DELETE triggers for all 25 known tables (75 writer-fence protections), requiring the connection to provide the matching baseline writer token via `ergora_writer_schema_version()`. Current `State` registers that baseline token and checks the application identity, schema version, tables, index and triggers on every connection; external, unversioned or legacy pre-consolidation (`v1`–`v6`) writers are denied writes because the function is missing or returns a different token. Raw SQLite reads do not depend on the writer function, and Ergora refuses unsupported legacy databases before taking write locks or checkpointing WAL sidecars.

This mechanism protects database DML against known old binaries. It does not isolate the same user or stop old processes writing files, running Agents or submitting external jobs. Stopping old services is therefore part of upgrading. Manually registering the function, deleting triggers or lowering user_version is not a supported downgrade method.

To return to an old binary, first stop all old and new processes, separately back up and retain the complete current home, restore the matching pre-upgrade database and file assets to the original location, then start the corresponding old version. An old snapshot excludes later changes; do not overwrite the only copy of new data with it. A git revert alone does not roll back data. Run records with absolute paths and trusted evaluator identities exist in the directory; do not silently rewrite JSON / digests to change directories. External ReMe is a retrieval projection and can be rebuilt after restore with `ergora project memory sync PROJECT --rebuild`; canonical memory and revisions still come from the local database. The complete task stack also requires external execution directories and services to be saved according to the [joint backup guide](../operations/backup-recovery.md).

Include retained external training state from earlier installations in the operator’s offline backup. SQLite migrations cover the control database only.
