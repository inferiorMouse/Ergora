# CLI Reference

English · [简体中文](../zh-CN/reference/cli.md) · [Documentation](../README.md)

Use the installed parser to inspect each operation, for example `ergora workflow run --help`.

## 1. Global Options and Output Contracts

Every `ergora` invocation accepts these top-level options before the subcommand:

```bash
ergora --help
```

- `--version`: Print the installed package version (`0.2.0`) and exit `0`.
- `--home HOME`: Override `ERGORA_HOME` (default `~/.local/share/ergora`) for one command.

For a complete command list, start with `ergora --help` and follow the help for the selected group.

Output and exit-code rules:

1. **Clean non-TTY output**: When stdout is not a TTY, `ergora` emits zero ANSI escape codes.
2. **Structured JSON receipts**: Machine-oriented commands write a JSON value to stdout and diagnostics to stderr.
3. **Explicit exit codes**:
   - `0`: Command completed (note that read-only inspection commands such as `ergora run graph leaf` return `0` even when the inspected historical run has `run.status: "failed"`).
   - `2`: Usage error, missing subcommand on non-TTY bare `ergora`, or rejected static validation.
   - Non-zero (`1` or command-specific): Runtime error, admission rejection, digest mismatch, or failed model invocation.

## 2. Setup, State, and Diagnostics

| Command | Purpose | Key Flags |
|---|---|---|
| `ergora doctor` | Check Python version, state directory, projects, and optional extras | `--json` |
| `ergora ui status` | Show active project summary, runs count, and theme | `--project`, `--json` |
| `ergora ui resume` | List recent sessions for a project | `--project`, `--json` |
| `ergora tools list` | List built-in agent and support component definitions | — |
| `ergora tools profiles` | Show installation profile recipes (`control`, `development`, `research`) | — |
| `ergora tools routing-profiles` | List five built-in multi-provider routing presets and model catalog | — |
| `ergora tools check` | Check registered project tool readiness | Project ID |
| `ergora tools remote-github` | Read GitHub repositories, issues, pull requests or exact branch refs | `--repo` on the selected action |
| `ergora ops cluster` | Inspect cluster jobs, resource release and capacity | `list`, `probe`, `job-release`, `quota` |
| `ergora ops state info` | Inspect database schema version (`1`) without mutating state | — |
| `ergora ops state backup` | Create an offline checked backup of `$ERGORA_HOME` | `--offline` |
| `ergora ops state verify-backup` | Check an offline backup directory digest and structure | Backup path |
| `ergora ops state restore` | Restore a checked backup into an empty original `$ERGORA_HOME` | `--offline` |
| `ergora ops state recovery-scope` | Inspect recovery scope for a Development Task | `--task`, `--expected` |
| `ergora ops services` | Inspect and manage local control-plane and reference services | Subcommand `--help` |

Read [Backup and recovery](../operations/backup-recovery.md) and [Diagnose and manage services](../operations/services.md) for operational details.

## 3. Interactive UI, TUI, and Themes

| Command | Purpose | Key Flags |
|---|---|---|
| `ergora ui web` | Start the local Obsidian Dark web console on loopback (`127.0.0.1`) | `--port` |
| `ergora ui terminal` | Open the full-screen terminal console | `--project`, `-p`, `-c`, `-r`, `--mode`, `--model`, `--goal`, `--yes`, `--animation-mode`, `--banner`, `--allow-shell` |
| `ergora ui keymap` | Show, override, or reset keyboard shortcuts in `keybindings.json` | `--set`, `--reset`, `--json` |
| `ergora ui theme show` | Show Obsidian palette and brand metadata | `--json` |
| `ergora ui theme animations` | List all 26 built-in animations and custom packs | `--scene`, `--json` |
| `ergora ui theme banner` | Preview one monochrome or colored startup banner | `--scene`, `--mode`, `--rate`, `--seed`, `--color`, `--json` |
| `ergora ui theme import-gif` | Convert a local GIF into a local `$ERGORA_HOME` animation pack | `--scene`, `--id`, `--title`, `--cols`, `--max-frames`, `--fps` |
| `ergora ui pet catalog` | List curated `awesome-codex-pet` slugs | `--theme`, `--json` |
| `ergora ui pet install` | Install one local pet pack from a curated slug or local `pet.json` directory | `target`, `--from-dir`, `--slug`, `--cols`, `--timeout` |
| `ergora ui pet list` | List installed local packs | `--json` |
| `ergora ui pet preview` | Preview one animation | `--id`, `--scene`, `--color`, `--json` |

Read [Interactive TUI, Console Shortcuts, and Themes](../operations/tui-and-themes.md) for interactive usage.

## 4. Projects and Issues

| Command | Purpose | Key Flags |
|---|---|---|
| `ergora project add` | Register a Git repository as an Ergora project | `--repo` |
| `ergora project list` | List projects | — |
| `ergora project show` | Inspect bindings and revision | PROJECT |
| `ergora project bind` | Save a typed tool or issue-tracker binding for one revision | `--binding`, `--revision` |
| `ergora project role-bindings` | Show per-role backend, model, and effort matrix for a project | `--template` |
| `ergora project bind-roles` | Preview or atomically apply multi-role bindings by revision and digest | `--profile`, `--template`, `--set`, `--tool-model`, `--tool-effort`, `--revision`, `--dry-run`, `--preview-sha256` |
| `ergora project issue show` | Read one GitHub or GitLab issue as read-only context | Project ID, issue number |
| `ergora project issue capture` | Save one immutable content-addressed issue snapshot | `--revision` |
| `ergora project issue snapshots` | Page through saved snapshots | `--limit`, `--after` |
| `ergora project issue snapshot` | Read a saved snapshot | PROJECT SHA256 |
| `ergora project issue link-task` | Link a saved snapshot to a task | `--creation-sha256`, `--revision`, `--reason` |
| `ergora project issue links` | Page through saved links | `--snapshot`, `--task`, `--limit`, `--after` |

Read [Register a project](../projects/registration.md) and [Project issues](../projects/issues.md).

## 5. Templates, Workflows, and Composition

| Command | Purpose | Key Flags |
|---|---|---|
| `ergora workflow autopilot` | Run config-driven profiles, pluggable `auto`/`human` checkpoints, and Supervisor chat | `profile`, `start`, `advance`, `status`, `events`, `runs`, `decide`, `stop`, `checkpoint`, `chat`, `handoff` |
| `ergora workflow autopilot init` | Write starter YAML to stdout or create a new config file | `--workflow PRESET`, `--out FILE` |
| `ergora workflow agents list` | List stored Agent definitions | `--role`, `--specialty` |
| `ergora workflow presets` | List the bundled composition presets | — |
| `ergora workflow lock` | Write the exact package digests and grant for a bundled preset or installed workflow | `--preset PRESET` or `ID VERSION --grant FILE`, `-o LOCKFILE` |
| `ergora workflow sync` | Verify a lock and install its missing packages offline | `LOCKFILE`, `--source MANIFEST_DIR_OR_ZIP`, `--check` to verify without installing |
| `ergora workflow install-preset` | Import a preset workflow and its versioned specialist agents | Preset ID |
| `ergora workflow list` | List workflow definitions | — |
| `ergora workflow show` | Inspect one version | `--material` |
| `ergora workflow preview` | Resolve graph expansion and permissions under a grant (`preview_sha256`) | `--grant`, `--admission` |
| `ergora workflow freeze-manifest` | Freeze an immutable static manifest bound to `--preview-sha256` | `--grant`, `--preview-sha256` |
| `ergora workflow verify-manifest` | Check a frozen manifest digest offline | Manifest path |
| `ergora workflow prepare-from-manifest` | Assemble one specialist leaf input bundle and digest | `--task FILE`, `--directory`, `--max-prompt-bytes`, `--original-evidence RUN_ID INPUT_SHA256 RESULT_SHA256` |
| `ergora workflow verify-input` | Check a prepared leaf input bundle offline | Input directory |
| `ergora workflow check-input` | Run static admission checks for one project and leaf input | `--input-digest`, `--mode`, `--original-evidence RUN_ID INPUT_SHA256 RESULT_SHA256`, `--backend`, `--model`, `--effort`, `--use-project-bindings`, `--routing-profile`, `--allow-provider-switch`, `--backend-reason`, `--codex-config` |
| `ergora workflow run-input` | Invoke one admitted leaf under strict read-only policy | `--input-digest`, `--mode`, `--original-evidence RUN_ID INPUT_SHA256 RESULT_SHA256`, `--backend`, `--model`, `--effort`, `--use-project-bindings`, `--routing-profile`, `--allow-provider-switch`, `--backend-reason`, `--codex-config`, `--inactivity-timeout`, `--timeout` |
| `ergora run graph leaf` | Inspect original input, prompt, and result receipts for one run ID | `--max-result-bytes` |
| `ergora workflow revise` | Check or publish a revision | `--base-digest`, `--document`, `--check`, `--impact` |
| `ergora workflow plan-revisions` | Inspect a revision plan | SELECTION |

Autopilot `start`, `advance`, `status`, and `decide` default to JSON. Use `--compact` in JSON mode to omit large inline text, or `--format human` for a summary. `stop` and the `handoff` subcommands also accept `--format json` or `--format human`. `chat` defaults to human output and accepts `--format json` for a structured reply.

Read [Getting Started](../getting-started.md) and [Single-leaf calls](../definitions/workflows/leaf-calls.md).

## 6. Graphs, Jobs and fixed checks

Use `ergora workflow run` or `ergora workflow autopilot start` to dispatch a graph. Both share the bounded execution kernel. Job nodes select a granted `local` or `k8s` runner through the workflow request. Use `ergora run graph receipts --help` for original receipts. Autopilot status exposes resource measurements. [Receipt fields](contracts.md)

| Command Group | Primary Commands | Purpose |
|---|---|---|
| `ergora run candidate-check` | `authorize`, `status`, `stop`, `worker` | Authorize a fixed check for an exported candidate, read its original receipt, or stop the job. |
| `ergora run agent` | `run`, `sessions`, `session`, `continuation-receipt`, `continue`, `stop`, `runs`, `output` | Invoke registered backends (`--prompt FILE`) and inspect Agent runs and sessions |
| `ergora tools native forgekernel --help` | `plan`, `prepare`, `list`, `run`, `status` | Run bounded native kernel campaigns (`ForgeKernel`) |
| `ergora ops gpu-pool` | `inspect`, `request`, `cancel`, `release`, `reconcile`, `close` | Manage explicit local GPU leases with subreaper protection |

[Registered candidate checks](../development/run-and-recover.md) · [Graph decisions](../improvement/campaigns.md)

## 7. Review, Handoff, Memory, Skills, and Research

| Command Group | Primary Commands | Purpose |
|---|---|---|
| `ergora run review` | `prepare`, `collect`, `read-source`, `prepare-input`, `verify-input`, `prepare-finding`, `verify`, `read`, `report` | Build offline Git/PR review packets, check findings, and export evidence reports |
| `ergora run handoff` | `verify`, `read` | Check and inspect structured handoff packets by SHA-256 |
| `ergora run retrospective` | `prepare`, `prepare-memory`, `prepare-workflow`, `prepare-document`, `check*`, `export*`, `apply-document` | Convert checked findings into source-bound Skill, memory, workflow, or doc candidates |
| `ergora run retrospective observe` | `PROJECT --run ID --snapshot DIGEST --suite FILE --endpoint URL --wall-share FRACTION --cost-share FRACTION` | Request one bounded hypothesis from a completed run. |
| `ergora run retrospective verify` | `PROJECT --proposal DIGEST --suite FILE --expected-best DIGEST` | Replay both immutable workflows and record the selection. [Observer and replay](../improvement/retrospectives.md) |
| `ergora project memory` | `list`, `catalog`, `search`, `save`, `history`, `delete`, `restore`, `sync`, `shared` | Store and retrieve project memory in SQLite or optional ReMe HTTP |
| `ergora project skill` | `import`, `list`, `export`, `adopt`, `rollback` | Manage versioned Skills and list bundled shared Skill IDs |
| `ergora run evaluation` | `register`, `run`, `list`, `show`, `compare` | Run paired evaluation suites and compare candidate metrics |
| `ergora project research` | `run`, `list`, `show`, `cancel`, `proposal`, `review` | Collect bounded explicit-URL source snapshots and review proposals |

Read [Review materials](../review/materials.md) and [Improvement workflow](../improvement/workflow.md).
