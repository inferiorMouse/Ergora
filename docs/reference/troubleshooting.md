# Troubleshooting

English · [简体中文](../zh-CN/reference/troubleshooting.md) · [Documentation](../README.md)

Use this guide to diagnose installation and runtime failures in Ergora `0.2.0`.

## 1. Installation and Web Console Issues

### `ergora ui web` fails after bare `pip install .`

- **Symptom**: Running `ergora ui web` reports missing `fastapi` or `uvicorn`.
- **Cause**: Core `[project].dependencies` installs only `PyYAML` and `jsonschema`. Bare `pip install .` omits the `web` extra, while `bash scripts/install.sh` installs `web` by default.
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
- **Fix**: Pass `--max-prompt-bytes 65536`:

```bash
ergora workflow prepare-from-manifest "$MANIFEST_PATH" root/map \
  --task "$WORK_DIR/task.json" --directory "$WORK_DIR/flow-input" --max-prompt-bytes 65536
```

### Digest mismatch on `freeze-manifest`, `check-input`, or `run-input`

- **Symptom**: Ergora rejects `--preview-sha256` or `--input-digest` after you edit `grant.json` or `task.json`.
- **Cause**: Ergora pins every state-changing step to the exact content hash from the previous preview or prepare step to block silent drift.
- **Fix**: Rerun `workflow preview` (then refresh `PREVIEW_SHA`) or rerun `workflow prepare-from-manifest` (then refresh `INPUT_DIGEST`).

### Default Codex route fails while explicit provider config works

- **Symptom**: `ergora workflow run-input` fails with a routing or authentication error using default Codex login, even though `check-input` passed.
- **Cause**: `check-input` checks static contracts and permissions offline without contacting the model provider. Some environments require an explicit provider TOML config instead of default workspace routing.
- **Fix**: Inspect the failed run offline with `ergora run graph leaf demo-opt "$RUN_ID"` (the reader returns exit `0` with `run.status: "failed"`, `input.available: true`, `result.available: false`), then rerun with `--codex-config "$CODEX_CONFIG"` pointing to your private provider TOML file.

## 3. State Backup and Upgrade Issues

### `ergora ops state backup --offline` fails on a symbolic link

- **Symptom**: `ERROR: State backup does not follow symbolic links or reparse points: ...`
- **Cause**: By design, `ergora ops state backup` rejects symlinks inside `$ERGORA_HOME` (for example, a `.venv` placed inside the control home) so backups never leak outside paths.
- **Fix**: Keep virtual environments and business repositories outside `$ERGORA_HOME`. Stop active writers, move extraneous symlinked directories out of `$ERGORA_HOME`, and rerun `ergora ops state backup "$BACKUP/control" --offline` followed by `ergora ops state verify-backup "$BACKUP/control"`.

### Database schema mismatch after switching Ergora builds

- **Symptom**: Ergora reports `Unsupported database schema ...; this Ergora supports consolidated schema 2`.
- **Cause**: Both legacy pre-consolidation databases and newer schema versions are refused without mutating existing files or WAL sidecars.
- **Fix**: Never downgrade an application directly against an incompatible database. Keep or back up the existing home directory, initialize a fresh home for this release, or restore both the matching Ergora release and its corresponding offline backup from [State migrations](../architecture/state-migrations.md) and [Backup and recovery](../operations/backup-recovery.md).

## 4. TUI, Keybindings, and Custom Pet Issues

### `ergora ui keymap` or `ergora ui terminal` fails on corrupt `keybindings.json`

- **Symptom**: Explicit `ValueError` referencing `$ERGORA_HOME/keybindings.json`.
- **Cause**: Invalid JSON, unknown action ID, or symlinked config file.
- **Fix**: Reset defaults cleanly:

```bash
ergora ui keymap --reset
```

### `ergora ui pet install` rejects a URL or image

- **Symptom**: Remote install fails with host, redirect, or image size error.
- **Cause**: `ergora ui pet install` permits only curated HTTPS downloads from `raw.githubusercontent.com`, blocks redirects and non-public IP addresses, allows only `.png`, `.webp`, and `.gif` files, and caps frames at `4,000,000` pixels (`4096 px` max edge).
- **Fix**: Use one of the 23 curated slugs (`ergora ui pet catalog`), or resize the local spritesheet and install offline with `ergora ui pet install /path/to/pet-dir --from-dir --slug my-pet`.

### `!command` rejected inside `ergora ui terminal`

- **Symptom**: Entering `!git status` inside the TUI reports blocked local shell execution.
- **Cause**: Ergora blocks direct command execution by default for safety.
- **Fix**: Start the TUI with `ergora ui terminal --allow-shell`. Commands still run via `argv` without shell expansion, with closed `stdin`, bounded timeout, and truncated output.

## 5. Windows and WSL2 Boundaries

The native Windows CLI supports the local console, project registration and static composition checks. Linux GPU leases and task MCP require Linux kernel facilities. Run those operations in Linux or WSL2 using its own virtual environment and control directory. [Windows installation](../install/windows.md)
