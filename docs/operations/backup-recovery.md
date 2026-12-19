# Back up and restore the local task stack

English · [简体中文](../zh-CN/operations/backup-recovery.md) · [Documentation](../README.md)

Complete task recovery requires the control home, execution configuration/state, Temporal database and business Git repositories from the same offline window. `ergora ops state backup` covers only the control home. It does not back up execution data registered elsewhere or stop services. This recipe combines the existing control backup commands with GNU tar on Linux.

## Identify the scope and stop writers

Set `CONTROL` below to the original data home's actual absolute path. Run `ergora --home "$CONTROL" project show PROJECT --raw` and record the project revision, repository, and `registration.definition.execution` fields `installation`, `config_directory` and `state_directory`. Include every project sharing that stack. Separately record the Ergora source/version, Python/dependency versions, tool versions and available authentication methods. Manage credentials privately; keep them out of Git and public reports.

Check original graph and Job receipts before stopping writers. Record unresolved operations. If older installations kept external training state, include those operator-owned directories in the same offline backup.

Replace these variables with the actual registered absolute paths. This example assumes disjoint directories; enumerate every directory for multiple projects/stacks and remove overlaps. Keep the backup outside those directories and outside temporary storage subject to cleanup.

```bash
CONTROL="$HOME/.local/share/ergora"
CONFIG="$HOME/ergora-local/config"
STATE="$HOME/ergora-local/state"
INSTALLATION="$HOME/ergora-local/installation"
REPO="$HOME/project/my-project"
BACKUP="$HOME/ergora-backups/snapshot-001"
```

|Location|Required recovery content|
|---|---|
|Control home|Control SQLite, project registration/history, Skill/Agent/Workflow assets, source and invocation snapshots; `state backup` checks its manifest and domain identities|
|`CONFIG`|Complete project, adapter, permission, backend and service configuration; preserve private configuration and authentication references|
|`STATE`|`tasks/`, `ergora/task-*` intents/attempts/receipts/reconciliation, original request roots/receipts/artifacts/approvals/fences, all ledgers, Temporal database/sidecars, workspaces, mirrors, process records and logs|
|Business Git repository|Complete `.git` and working tree, including uncommitted files; a remote or `git bundle --all` alone cannot preserve all runtime workspaces|
|Execution installation and dependencies|Compatible reference/Ergora, original interpreter/venv and tool binaries; symbolic links preserve the link, so save their targets separately or ensure restoration at the original paths|

Git worktrees may refer to a mirror in the original `STATE` through absolute paths. Include other repositories, external Git directories, LFS objects and tool runtime data according to the actual dependencies. Do not dereference links and replace the original workspace structure while backing up.

## Create and verify the offline copy

After confirming services and external jobs have stopped, run these commands in one terminal. GNU tar preserves files, file/directory modes, directories and symbolic-link targets; Linux does not use symbolic-link mode bits to authorize access. This recipe does not promise ACL/extended-attribute preservation, cross-platform recovery or a consistent online multi-database snapshot.

```bash
umask 077
mkdir -p "$(dirname "$BACKUP")"
mkdir "$BACKUP"
ergora --home "$CONTROL" ops state recovery-scope PROJECT --task ORIGINAL_TASK > "$BACKUP/scope.json"
ergora --home "$CONTROL" ops state backup "$BACKUP/control" --offline
ergora --home "$CONTROL" ops state verify-backup "$BACKUP/control"

tar --create --preserve-permissions --file "$BACKUP/execution.tar" \
  --directory / -- "${CONFIG#/}" "${STATE#/}" \
  "${INSTALLATION#/}" "${REPO#/}"
tar --compare --file "$BACKUP/execution.tar" --directory /
(cd "$BACKUP" && sha256sum execution.tar > execution.tar.sha256)
```

For the registered local Supervisor stack, `recovery-scope` lists the original roots, canonical Git metadata directories and the SQLite file selected by the local Temporal service. Inspect the report before creating the tar archive. Include all external Git metadata directories, paths listed under `git.alternate_object_directories` and `git.alternate_file_targets`, and any `payload_path` for the database or a sidecar outside the archived directories. Preserve each symlink as well as its target, including links that resolve to the Git directories. For a repository that borrows Git objects, the command checks the reachable object history offline. The optional `--task` records one task's verified local creation and submission identities, including a saved run ID when available. Retain the discovery output privately as trusted evidence of the offline window.

The command reads the control catalog and any retained write-ahead log (WAL) in private temporary storage. If the original control database has a retained rollback journal, recover that offline state before capturing the report.

Stop on any failure. Do not move original directories or claim a usable backup afterward. `tar --compare` compares the archive with the current original directories; do not restart writers before it. Keep the control command's manifest SHA, and retain the archive SHA plus directory/version inventory in a trusted location. Digests verify transfer integrity; they do not authenticate the backup's origin. Treat backups containing credentials as private files.

## Restore on the same platform at the original paths

Verify the originals and archive, then move each existing `CONTROL`, `CONFIG`, `STATE`, `INSTALLATION`, `REPO` and any separately archived dependency to a newly created retention location. Preserve all original directories; restoration targets must not exist. A new machine still requires the original absolute paths and matching runtime dependencies: JSON paths are not rewritten. Check symbolic-link interpreter/tool targets and versions first. Do not use `project register` to recreate original tasks or replace missing ownership records with a new ledger.

```bash
ergora --home "$CONTROL" ops state verify-backup "$BACKUP/control"
(cd "$BACKUP" && sha256sum --check execution.tar.sha256)
```

After preserving the original directories and confirming that every target is absent:

```bash
ergora --home "$CONTROL" ops state restore "$BACKUP/control" --offline
tar --extract --preserve-permissions --keep-old-files \
  --file "$BACKUP/execution.tar" --directory /
tar --compare --file "$BACKUP/execution.tar" --directory /
ergora --home "$CONTROL" ops state recovery-scope PROJECT --task ORIGINAL_TASK --expected "$BACKUP/scope.json"
```

Extract only a trusted archive you just verified, into paths writable by your current user. `--keep-old-files` fails on an existing file; a failed extraction may leave partial files. Keep services stopped, preserve that state and identify missing items before proceeding. The control-home interface stages, rechecks and publishes without overwriting; it does not make the external tar extraction transactional.

Run the comparison while writers are still stopped, with the task selector used before backup. It refuses a missing or changed SQLite target even when tar preserved the symlink. Continue with the original task envelopes, creation/submission/cancellation/reconciliation records, request/receipt/artifact digests, original owner approvals and leases. Check original candidate SHAs, refs and uncommitted state in every business repository, mirror and worktree. Use the original database tools to check SQLite integrity. Logical data and task identities should remain intact; physical database pages or logs after startup may differ.

Check the Temporal namespace retention before starting an older backup. Retention uses the timestamps in the restored database, so the server can remove closed histories on startup. Keep the offline backup and required History exports. Rehearse older History reads on an isolated copy with a compatible server and retention settings that preserve the selected runs before starting workers on the restored stack.

Restart only the registered services needed for the selected run. Inspect original receipts again before resuming work.

Native Windows control homes can use the [Windows backup commands](../install/windows.md#upgrade-back-up-and-uninstall). The GNU tar/Supervisor full-stack recipe here is for Linux/WSL2. Remote Temporal, MLflow, ReMe, issue systems and path-changing migration require their own recovery procedures and separate acceptance. Explicitly rebuild ReMe's retrieval projection from the control database using the [daily-use guide](../install/upgrades.md#upgrades-and-persistent-data).
