# Troubleshooting

English · [简体中文](../zh-CN/reference/troubleshooting.md) · [Documentation](../README.md)

Use this guide to diagnose installation and runtime failures in Ergora `0.2.0`.

## 1. Installation and Web Console Issues

### `ergora ui web` fails after bare `pip install .`

- **Symptom**: Running `ergora ui web` reports missing `fastapi` or `uvicorn`.
- **Cause**: Bare `pip install .` omits the `web` extra, while `bash scripts/install.sh` installs `web` by default.
- **Fix**: Install the `web` extra in the same virtual environment:

```bash
.venv/bin/pip install '.[web]'
```

### `scripts/install.sh` refuses to overwrite `~/.local/bin/ergora`

- **Symptom**: The installer prints `Existing ~/.local/bin/ergora belongs to another installation. Choose ERGORA_BIN_DIR.`
- **Cause**: `~/.local/bin/ergora` points to a different virtual environment or release directory.
- **Fix**: Either install into an alternate directory (`ERGORA_BIN_DIR="$HOME/bin" bash scripts/install.sh`) or inspect and remove the stale symlink before rerunning `scripts/install.sh`.

### Loopback HTTP POST rejected with 403 or Origin error

- **Symptom**: Direct `curl` POST calls to `http://127.0.0.1:8977/api/...` fail.
- **Cause**: The local console guards mutating endpoints with loopback `Origin` checks and the `X-Ergora-Request: 1` header.
- **Fix**: Use the web UI, the `ergora` CLI (which shares the same use cases directly), or pass explicit loopback `Origin` and `X-Ergora-Request: 1` headers when scripting locally.

## 2. Composition and Leaf Execution Issues

### `prepare-from-manifest` fails on prompt byte cap

- **Symptom**. `prepare-from-manifest` rejects a complete compiled input over the `--max-prompt-bytes` limit.
- **Cause**. The cap covers the complete task plus all inherited and leaf resources.

Inspect the task and resources before raising the cap. This example uses the tutorial leaf with a 65,536-byte budget and a new output directory.

```bash
ergora workflow plumbing prepare-from-manifest "$MANIFEST_PATH" root/author \
  --task "$WORK_DIR/task.json" --directory "$WORK_DIR/flow-input" --max-prompt-bytes 65536
```

### Digest mismatch on `freeze-manifest`, `check-input`, or `run-input`

A changed grant requires a new preview and freeze. A changed task requires a newly prepared input. Edits outside an existing bundle leave its frozen copies intact. Verify the bundle and compare the digest from its own receipt before retrying. Keep the original if verification fails.

### Static admission passes but the provider fails

Check the selected backend in the admission receipt. The tutorial's `root/author` defaults to Antigravity CLI. Check [installation and authentication](../agents/configuration.md) for that client. An explicit `--codex-config` applies to a Codex binding. `check-input` cannot establish provider readiness.

If the attempt has a run ID, inspect `ergora workflow plumbing graph leaf demo-opt "$RUN_ID"` before invoking again. A successful read can show `run.status: failed`. Check the original input, error and result availability.

## 3. State Backup and Upgrade Issues

### `ergora ops state backup DIRECTORY --offline` fails on a symbolic link

- **Symptom**: `ERROR: State backup does not follow symbolic links or reparse points: ...`
- **Cause**: By design, `ergora ops state backup` rejects symlinks inside `$ERGORA_HOME` (for example, a `.venv` placed inside the control home) so backups never leak outside paths.
- **Fix**: Keep virtual environments and business repositories outside `$ERGORA_HOME`. Stop active writers, move extraneous symlinked directories out of `$ERGORA_HOME`, and rerun `ergora ops state backup "$BACKUP/control" --offline` followed by `ergora ops state verify-backup "$BACKUP/control"`.

### Database schema mismatch after switching Ergora builds

Run `ergora ops state info` before opening the home for writing. Compare `database_schema_version` with `current_schema_version` (3). A validated version 2 database can be inspected and backed up offline. Stop writers and [back up the full stack](../operations/backup-recovery.md) first. The first normal writable open takes a migration backup and requires both `kernel_runs` and `memory_mirrors` to be empty.

If either contains data, use the matching release to inspect and archive those records. For an unsupported schema or rollback, restore the matching release and offline backup together. [Migration and rollback](../architecture/state-migrations.md)

## 4. TUI and Keybindings

### `ergora ui keymap` or `ergora ui terminal` fails on corrupt `keybindings.json`

- **Symptom**: Explicit `ValueError` referencing `$ERGORA_HOME/keybindings.json`.
- **Cause**: Invalid JSON, unknown action ID, or symlinked config file.
- **Fix**: Reset defaults cleanly:

```bash
ergora ui keymap --reset
```

### `!command` rejected inside `ergora ui terminal`

- **Symptom**: Entering `!git status` inside the TUI reports blocked local shell execution.
- **Cause**: Ergora blocks direct command execution by default for safety.
- **Fix**: Start the TUI with `ergora ui terminal --allow-shell`. Commands still run via `argv` without shell expansion, with closed `stdin`, bounded timeout, and truncated output.

## 5. Windows and WSL2 Boundaries

The native Windows CLI supports the local console, project registration and static composition checks. Linux GPU leases and task MCP require Linux kernel facilities. Run those operations in Linux or WSL2 using its own virtual environment and control directory. [Windows installation](../install/windows.md)
