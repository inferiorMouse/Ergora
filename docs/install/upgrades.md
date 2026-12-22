# Upgrade or rebuild a persistent installation

English · [简体中文](../zh-CN/install/upgrades.md) · [Documentation](../README.md)

## Upgrades and persistent data

Before upgrading, stop the console, workers, executors and other CLI work, check in-flight task status, and back up the complete persistent directories and business repository. Check the data home with `ergora ops state info`. Keep the original data home and matching application available to read or recover earlier runs. See [Database upgrades](../architecture/state-migrations.md) for specific versions, error handling and rollback steps.

If data already exists, use the application that supports that data home and stop the relevant work before running the following commands (see the [Windows guide](windows.md#upgrade-back-up-and-uninstall) for PowerShell path examples):

```bash
ergora ops state info
ergora ops state backup "$HOME/ergora-backups/snapshot-001" --offline
ergora ops state verify-backup "$HOME/ergora-backups/snapshot-001"
```

The backup directory must be a new directory outside the data home. The tool saves a consistent database snapshot, regular files, file modes and empty directories, checks the domain identities of Skill/source snapshots, and returns a manifest SHA. It does not upgrade an old database first; `ergora ops state info` also does not create a database when no data exists. `--offline` means that you have stopped writers; the tool does not stop services or external jobs for you.

Before restoring, move the existing home elsewhere to retain it, then run `ergora ops state restore BACKUP_DIRECTORY --offline`; for a custom home, use the global option in `ergora --home ORIGINAL_HOME ops state restore BACKUP_DIRECTORY --offline`. The first version requires the same platform and original home, and the target must not exist. It publishes the directory only after verification, copying and a second successful check, without overwriting an existing target. It preserves absolute paths and evidence digests in JSON. Restore and reconcile business repositories and external services separately.

The application and database have separate versions. Keep the exact release, interpreter and installation profile with the full offline backup. This build supports schema 3 (`ERG3`) and refuses older schema 2 (`ERG2`) homes fail-fast before backup or migration; use a matching schema 2 release to inspect or archive an `ERG2` home before initializing a fresh schema 3 home. Read [migration and rollback](../architecture/state-migrations.md) before opening the home. To roll back, save any newer data separately and restore the previous release and its matching backup at the original path.

## Move to another machine or rebuild a new project

On the new machine, reinstall from the same branch or pinned commit and prepare Python, Git, Agent authentication and optional services for the selected platform. Use persistent locations for source, application, control home and business Git. Configure the installation locations with `ERGORA_INSTALL_ROOT`/`ERGORA_BIN_DIR`, and runtime data separately with `ERGORA_HOME` or the global `--home` option. If the new environment only needs the control plane, the complete reference stack is not required.

For a new project, follow the [getting started](../getting-started.md) to register the actual repository path again, select backends, import the exact preset and prepare grants/a complete manifest. The same definition package can retain its version and content digest; the project revision, configuration containing absolute paths and invocation input belong to this new environment. Share the complete definition package and any exact dependencies it needs. Preview JSON downloaded from the page cannot replace the complete manifest. Supply credentials again through tool login or an external environment; configuration stores only variable names.

To continue a historical Development Task, follow the [joint backup guide](../operations/backup-recovery.md) to restore the control home, external CONFIG/STATE, compatible application and business Git/worktrees on the same platform at their original absolute paths. Then check the original task/run, candidate, approvals and external jobs. `ergora ops state backup` covers only the control home; creating a new project or running register again does not restore the original run identity. Acceptance of a local rollback with matching application/state also does not establish recovery of an active workflow across machines. Install Windows and WSL2 separately; do not share an SQLite database being written to or copy a venv between them.

After changing the service's control home, fully reload the page before reading the current project and original operation records. Existing page forms have no guarantee of continued use across a server restart; browser cache stores selections and cannot replace server-side intents and receipts.

## Reproducible wheel builds and offline SSH rollouts

Use the stdlib-only helper `scripts/ci/release_deploy.py` to build a bit-reproducible wheel from a clean detached Git worktree and verify copy-mode (`UV_LINK_MODE=copy`, `MULTI_NLINK=0`) local or SSH deployments:

```bash
python3 scripts/ci/release_deploy.py --build --install-local
python3 scripts/ci/release_deploy.py --wheel ./dist/ergora-*.whl \
  --ssh operator@example-host --remote-offline --remote-no-deps
```

Pass `--remote-offline` (`UV_OFFLINE=1`), `--remote-no-deps` (paired with post-install `uv pip check`), and optionally `--remote-uv-cache-dir PATH` when upgrading air-gapped or intranet hosts with pre-installed dependencies or a local wheel cache.
