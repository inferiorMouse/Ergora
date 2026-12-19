# CLI Reference

English · [简体中文](../zh-CN/reference/cli.md) · [Documentation](../README.md)

Use the installed parser to inspect each operation, for example `ergora run start --help`.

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
   - `0`: Command completed (note that read-only inspection commands such as `ergora workflow plumbing graph leaf` return `0` even when the inspected historical run has `run.status: "failed"`).
   - `2`: Usage error, missing subcommand on non-TTY bare `ergora`, or rejected static validation.
   - Non-zero (`1` or command-specific): Runtime error, admission rejection, digest mismatch, or failed model invocation.

## 2. Setup, State, and Diagnostics

| Command | Purpose | Key Flags |
|---|---|---|
| `ergora doctor` | Check installation, optional extras, active project, recent Agent runs and theme | `--json` |
| `ergora ui resume` | List recent sessions for a project | `--project`, `--json` |
| `ergora tools list` | List built-in agent and support component definitions | — |
| `ergora tools profiles` | Show installation profile recipes (`control`, `development`, `research`) | — |
| `ergora doctor --project PROJECT` | Include tool readiness. Active checks require `--probe` and never call a model. | `--probe`, `--timeout 5`, `--json` |
| `ergora ops github` | Read GitHub repositories, issues, pull requests or exact branch refs | `--repo` on the selected action |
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
| `ergora ui terminal` | Open the full-screen terminal console | `--project`, `-p`, `-c`, `-r`, `--mode`, `--model`, `--goal`, `--yes`, `--banner`, `--allow-shell` |
| `ergora ui keymap` | Show, override, or reset keyboard shortcuts in `keybindings.json` | `--set`, `--reset`, `--json` |
| `ergora ui theme show` | Show Obsidian palette and brand metadata | `--json` |
| `ergora ui theme banner` | Print the plain-text banner | `--json` |

Read [Interactive TUI, Console Shortcuts, and Themes](../operations/tui-and-themes.md) for interactive usage.

## 4. Projects and Issues

| Command | Purpose | Key Flags |
|---|---|---|
| `ergora project add` | Register a Git repository as an Ergora project | `--repo` |
| `ergora project list` | List projects | — |
| `ergora project show PROJECT` | Show stored settings under `raw` and resolved bindings under `effective`. Select either view for its document alone. Proxy credentials stay redacted. | `--raw` or `--effective` |
| `ergora project bind` | Save a typed tool or issue-tracker binding for one revision | `--binding`, `--revision` |
| `ergora project role-bindings` | Show per-role backend, model, and effort matrix for a project | `--template` or `--preset` |
| `ergora project bind-roles` | Preview or atomically apply multi-role bindings by revision and digest | `--bindings-file`, `--template` or `--preset`, `--set`, `--tool-model`, `--tool-effort`, `--revision`, `--dry-run`, `--preview-sha256` |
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
| `ergora run` | Control Autopilot runs and human checkpoints | `start`, `advance`, `status`, `list`, `show`, `events`, `decide`, `pause`, `stop`, `resolve`, `profile`, `distill`, `init`, `checkpoint`, `note`, `chat`, `handoff` |
| `ergora run init` | Write starter YAML to stdout or a new file | `--workflow PRESET`, `--out FILE` |
| `ergora run list` | List recorded runs | `--project PROJECT` |
| `ergora run show RUN_ID` | Read the verified run record as JSON | — |
| `ergora run status RUN_ID` | Inspect the current decision, handoffs and optional events | `--events`, `--format human` |
| `ergora run pause RUN_ID` | Arm a human checkpoint without cancelling work in progress | `--format human` |
| `ergora run resolve OP_ID` | Reconcile the original external Job or Agent wait | `--attach`, `--confirm-absent`, `--abandon`, `--complete` |
| `ergora run decide` | Record evidence-backed decisions at final approval | `--adjudicate` JSON, `--adjudicate-file` FILE |
| `ergora workflow` | Manage workflow and Agent definitions | `presets`, `install-preset`, `list`, `show`, `preview`, `agents`, `import`, `export` |
| `ergora workflow plumbing` | Validate packages, freeze manifests and run standalone graphs | `check`, `file`, `prepare`, `prepare-manifest`, `show-manifest`, `run`, `graph` |
| `ergora workflow agents list` | List stored Agent definitions | `--role`, `--specialty` |
| `ergora workflow presets` | List bundled workflow presets | `--skills` includes all shared Skill IDs per preset |
| `ergora workflow plumbing lock` | Write the exact package digests and grant for a bundled preset or installed workflow | `--preset PRESET` or `ID VERSION --grant FILE`, `-o LOCKFILE` |
| `ergora workflow plumbing sync` | Verify a lock and install its missing packages offline | `LOCKFILE`, `--source MANIFEST_DIR_OR_ZIP`, `--check` to verify without installing |
| `ergora workflow install-preset` | Import a preset workflow and its versioned specialist agents | Preset ID |
| `ergora workflow list` | List workflow definitions | — |
| `ergora workflow show` | Inspect one version | `--material` |
| `ergora workflow preview` | Resolve graph expansion and permissions under a grant (`preview_sha256`) | `--grant`, `--admission` |
| `ergora workflow plumbing freeze-manifest` | Freeze an immutable static manifest bound to `--preview-sha256` | `--grant`, `--preview-sha256` |
| `ergora workflow plumbing verify-manifest` | Check a frozen manifest digest offline | Manifest path |
| `ergora workflow plumbing prepare-from-manifest` | Assemble one specialist leaf input bundle and digest | `--task FILE`, `--directory`, `--max-prompt-bytes` |
| `ergora workflow plumbing verify-input` | Check a prepared leaf input bundle offline | Input directory |
| `ergora workflow plumbing check-input` | Run static admission checks for one project and leaf input | `--input-digest`, `--mode`, `--backend`, `--model`, `--effort`, `--use-project-bindings`, `--allow-provider-switch`, `--backend-reason`, `--codex-config` |
| `ergora workflow plumbing run-input` | Invoke one admitted leaf under strict read-only policy | `--input-digest`, `--mode`, `--backend`, `--model`, `--effort`, `--use-project-bindings`, `--allow-provider-switch`, `--backend-reason`, `--codex-config`, `--inactivity-timeout`, `--timeout` |
| `ergora workflow plumbing graph leaf` | Inspect original input, prompt, and result receipts for one run ID | `--max-result-bytes` |
| `ergora workflow plumbing revise` | Check or publish a revision | `--base-digest`, `--document`, `--check`, `--impact` |
| `ergora workflow plumbing plan-revisions` | Inspect a revision plan | SELECTION |

Autopilot `start`, `advance`, `status`, and `decide` default to JSON. Use `--compact` in JSON mode to omit large inline text, or `--format human` for a summary. `stop` and the `handoff` subcommands also accept `--format json` or `--format human`. `chat` defaults to human output and accepts `--format json` for a structured reply.

Read [Getting Started](../getting-started.md) and [Single-leaf calls](../definitions/workflows/leaf-calls.md).

## 6. Graphs, Jobs and fixed checks

Use `ergora workflow plumbing run` or `ergora run start` to dispatch a graph. Both share the bounded execution kernel. Job nodes select a granted `local` or `k8s` runner through the workflow request. Use `ergora workflow plumbing graph receipts --help` for original receipts. Autopilot status exposes resource measurements. [Receipt fields](contracts.md)

| Command Group | Primary Commands | Purpose |
|---|---|---|
| `ergora workflow plumbing candidate-check` | `authorize`, `status`, `stop`, `worker` | Authorize a fixed check for an exported candidate, read its original receipt, or stop the job. |
| `ergora workflow plumbing agent` | `run`, `sessions`, `session`, `continuation-receipt`, `continue`, `stop`, `runs`, `output` | Invoke registered backends (`--prompt FILE`) and inspect Agent runs and sessions |
| `ergora tools native forgekernel --help` | `plan`, `prepare`, `list`, `run`, `status` | Run bounded native kernel campaigns (`ForgeKernel`) |
| `ergora ops gpu-pool` | `inspect`, `request`, `cancel`, `release`, `reconcile`, `close` | Manage explicit local GPU leases with subreaper protection |

[Registered candidate checks](../development/run-and-recover.md) · [Graph decisions](../improvement/campaigns.md)

## 7. Review, Handoff, Memory, Skills, and Research

| Command Group | Primary Commands | Purpose |
|---|---|---|
| `ergora review` | `prepare`, `plan`, `bundle-slices`, `compaction-index`, `repo-health`, `collect`, `import-preflight`, `hotspots`, `inspect`, `report`, `manual` | Import existing `preflight` reports with `import-preflight`. Use `report` to `aggregate` original reviewer results. |
| `ergora review inspect DIR` | `--sha256`, `--full` | Verify a local packet or external bundle offline. Pin the outer digest. Request full material with `--full`. |
| `ergora review manual` | `prepare-input`, `verify-input`, `run-input`, `prepare-graph-task`, `prepare-finding` | Bind individual reviewer inputs to verified sources and prepare finding validation. |
| `ergora review prepare PROJECT_DIR` | `--from-plan DIR --slice s0001 [--plan-sha256 SHA256] --requirements FILE --directory NEW_DIR` | Verify the plan against local commits and freeze one slice with a shared map. |
| `ergora review bundle-slices` | `--plan DIR --slice-result FILE --output NEW_DIR` | Repeat `--slice-result` per result. Check missing slices before an independent [`ergora-subsystem-audit`](../review/materials.md#cross-slice-audit). |
| `ergora workflow plumbing handoff` | `verify`, `read` | Check and inspect structured handoff packets by SHA-256 |
| `ergora workflow plumbing retrospective` | `prepare`, `prepare-memory`, `prepare-workflow`, `prepare-document`, `check*`, `export*`, `apply-document` | Convert checked findings into source-bound Skill, memory, workflow, or doc candidates |
| `ergora workflow plumbing retrospective observe` | `PROJECT --run ID --snapshot DIGEST --suite FILE --endpoint URL --wall-share FRACTION --cost-share FRACTION` | Request one bounded hypothesis from a completed run. |
| `ergora workflow plumbing retrospective verify` | `PROJECT --proposal DIGEST --suite FILE --expected-best DIGEST` | Replay both immutable workflows and record the selection. [Observer and replay](../improvement/retrospectives.md) |
| `ergora project memory import-reference` | `SPECIFICATION --revision N` | Preview a reference configuration import. Apply the reviewed preview with `--apply --preview-sha256 DIGEST` |
| `ergora project memory` | `list`, `catalog`, `search`, `save`, `history`, `delete`, `restore`, `sync`, `shared` | Store and retrieve project memory in SQLite or optional ReMe HTTP |
| `ergora project skill` | `import`, `list`, `export`, `adopt`, `rollback` | Manage versioned Skills and list bundled shared Skill IDs |
| `ergora workflow plumbing evaluation` | `register`, `run`, `list`, `show`, `compare` | Run paired evaluation suites and compare candidate metrics |
| `ergora project research` | `run`, `query`, `list`, `show`, `cancel`, `proposal`, `review` | Collect bounded explicit-URL source snapshots and review proposals |

Read [Review materials](../review/materials.md) and [Improvement workflow](../improvement/workflow.md).

## 8. Read-only experiment reports

| Command | What to look for |
|---|---|
| `ergora exp telemetry` | Compare completion rates, elapsed time, token use and retries by workflow and input size. |
| `ergora exp audit` | Find tool error bursts, permission denials in completed runs, grants with no observed use and incomplete receipts. |
| `ergora exp trajectories` | Follow individual runs, including successes, by run ID, status, rounds, retries and review signals. |

All three commands read existing state without starting work or changing permissions. Filter with `--project PROJECT` and `--workflow ID` before selecting the most recently updated runs. Set the run count with `--window N` or its alias `--limit N` (1–1000, default 50). The default output is YAML. Use `--json` for scripts.

```bash
ergora exp telemetry --project demo --workflow ergora-dev-loop --window 30
ergora exp audit --project demo --limit 10
ergora exp trajectories --project demo --window 5 --json
```

A missing measurement appears as `null`. A grant can go unobserved when a branch never ran or a receipt is incomplete. If the report shows `truncated: true`, narrow the selection.
