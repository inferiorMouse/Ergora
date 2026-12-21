# CLI Reference

English · [简体中文](../zh-CN/reference/cli.md) · [Documentation](../README.md)

Use the installed parser to inspect each operation, for example `ergora run start --help`.

| Group | Start here |
|---|---|
| `ergora run` | [Start, pause, decide or recover](../operations/autopilot.md) |
| `ergora review` | [Prepare and inspect exact review materials](../review/materials.md) |
| `ergora project` | [Register, configure or resume publication](../projects/registration.md) |
| `ergora workflow` | [Find presets, import definitions and preview](../definitions/workflows/compose.md). Use `ergora workflow plumbing` for individual operations. |
| `ergora tools` | Inspect components with `list` or `show` and installation recipes with `profiles` |
| `ergora ui` | Open the [console](../operations/console.md) or [terminal](../operations/tui-and-themes.md) |
| `ergora ops` | Inspect state, resources and GitHub, or [restore a backup](../operations/backup-recovery.md) |
| `ergora exp` | [Observe runs and verify improvements](../improvement/workflow.md) |
| `ergora session` | [Project live fence, pending gate, and next safe command for a run](../operations/autopilot.md#3-inspect-stream-progress-decide-adjust-checkpoints-and-stop) |
| `ergora doctor` | [Check local prerequisites or opt into bounded probes](#diagnose-and-repair) |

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
2. **Structured JSON receipts**: JSON commands write receipts to stdout and diagnostics to stderr. Some reports default to YAML. Select `--json` where supported.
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
| `ergora ops aggregate-evidence` | Summarize an archive | `--archive-dir`, `--out-dir` |
| `ergora ops github` | Read-only GitHub operations | `diagnostics`, `repo`, `issue`, `pr`, `refs` |
| `ergora ops cluster` | Inspect cluster jobs, resource release and capacity | `list`, `probe`, `job-release`, `quota` |
| `ergora ops state info` | Inspect database versions without migration | `supported` and `upgrade_required` in the result |
| `ergora ops state backup` | Create an offline checked backup of `$ERGORA_HOME` | `--offline` |
| `ergora ops state verify-backup` | Check an offline backup directory digest and structure | Backup path |
| `ergora ops state restore` | Move the original home aside. Restore requires the original path to be absent, even if the directory is empty. | `--offline` |
| `ergora ops state recovery-scope` | Inspect recovery scope for a Development Task | `--task`, `--expected` |

`ergora ops state info` reports the stored `database_schema_version` separately from the installed `current_schema_version` (3). A validated schema 2 database supports inspection and offline backup. Before a normal writable open, stop writers and follow [migration and rollback](../architecture/state-migrations.md). The upgrade requires both retired tables to be empty.

See [Backup and recovery](../operations/backup-recovery.md).

### Diagnose and repair

`ergora doctor --project PROJECT --json` uses effective bindings to show installation, version, authentication, connectivity, task prerequisites and repair guidance, with the project revision and configuration digest. By default, it checks local installation only, without connecting to external services or calling models. `ergora doctor --project PROJECT --probe --timeout 5` actively checks native CLI versions, Codex credential status and search endpoint TCP reachability. `--timeout` is a shared 1–30 second budget for all active probes; local installation checks and process cleanup are counted separately. The tool bindings page provides the same active probe entry. Its API is `POST /api/projects/PROJECT/doctor`, with body `{"timeout":5}` and the existing local write-request header `X-Ergora-Request: 1`.

`credentials_present` means only that credentials exist in the CLI/environment; it does not establish account, quota or model availability. `tcp_reachable` establishes only transport reachability, not service protocol, authorization, namespace or worker readiness. `not_checked`, `not_confirmed`, timeouts and exhausted budgets cannot count as passing. `ergora doctor` skips custom commands. Claude authentication and real tasks still need explicit acceptance according to the repair guidance. `task_availability: available` means only that local prerequisites such as SQLite/manual operations are available, rather than formal six-stage acceptance. Raw probe output is neither returned nor persisted; only version numbers or status are returned.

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
| `ergora project register FILE --revision REVISION` | Publish a unified definition | `--revision 0` for creation, current revision for updates |
| `ergora project registration PROJECT` | Inspect publication status and file consistency | — |
| `ergora project resume-registration PROJECT --revision REVISION` | Resume the original saved publication intent | `--revision CURRENT_REVISION` |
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
| `ergora project issue` | [Record and reconcile candidate actions](../projects/candidate-actions.md) | `candidate-observe`, `review-link`, `review-link-show`, `writeback-prepare`, `writeback-label-prepare`, `writeback-send`, `writeback-status`, `writeback-observe` |

Read [Register a project](../projects/registration.md) and [Project issues](../projects/issues.md).

## 5. Templates, Workflows, and Composition

| Command | Purpose | Key Flags |
|---|---|---|
| `ergora run` | Control Autopilot runs and human checkpoints | `start`, `advance`, `status`, `list`, `show`, `events`, `decide`, `pause`, `stop`, `resolve`, `profile`, `distill`, `init`, `checkpoint`, `note`, `chat`, `handoff` |
| `ergora run init` | Write starter YAML to stdout or a new file | `--workflow PRESET`, `--out FILE` |
| `ergora run start CONFIG` | Start a checkpointed workflow. Freeze before advancing with `--no-advance`. | `--workspace-dir`, `--leaf-skill` |
| `ergora run advance RUN_ID` | Continue the saved run under its remaining budget | `--retry-failed`, `--stream` |
| `ergora run list` | List recorded runs | `--project PROJECT` |
| `ergora run show RUN_ID` | Read the verified run record as JSON | — |
| `ergora run status RUN_ID` | Inspect the current decision, handoffs and optional events | `--events`, `--format human` |
| `ergora run pause RUN_ID` | Arm a human checkpoint without cancelling work in progress | `--format human` |
| `ergora run resolve` | Supply the original `OP_ID` and one resolution for an external Job or Agent wait | `--attach`, `--confirm-absent`, `--abandon`, `--complete` |
| `ergora run decide` | Record evidence-backed decisions at final approval | `--adjudicate` JSON, `--adjudicate-file` FILE |
| `ergora run stop RUN_ID` | Request STOP and inspect outstanding cleanup | `--reason` |
| `ergora run handoff` | Manage evidence for an accepted handoff | `export`, `list`, `inspect`, `attach-evidence`, `verify` |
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

Use `ergora workflow plumbing run` or `ergora run start` to dispatch a graph. Both share the bounded execution kernel. Job nodes select a granted `local` or `k8s` runner through the workflow request. Autopilot status exposes resource measurements. [Receipt fields](contracts.md)

| Command Group | Primary Commands | Purpose |
|---|---|---|
| `ergora workflow plumbing graph` | `inspect`, `leaf`, `recover` | Inspect a saved graph or leaf and recover the original graph. |
| `ergora workflow plumbing candidate-check` | `authorize`, `status`, `stop`, `worker` | Authorize a fixed check for an exported candidate, read its original receipt, or stop the job. |
| `ergora workflow plumbing agent` | `run`, `sessions`, `session`, `continuation-receipt`, `continue`, `stop`, `runs`, `output` | Invoke a registered backend or inspect original runs and sessions. |
| `ergora ops gpu-pool` | `inspect`, `request`, `cancel`, `release`, `reconcile`, `close` | Manage explicit local GPU leases with subreaper protection |

[Registered candidate checks](../development/run-and-recover.md)

## 7. Review, Handoff, Memory, Skills, and Research

| Command Group | Primary Commands | Purpose |
|---|---|---|
| `ergora review plan` | `--base`, `--head`, `--directory` | Plan slices for pinned local commits. Use `compaction-index`, `repo-health` and `hotspots` to inspect context. |
| `ergora review collect` | `--binding`, `--number`, `--requirements`, `--directory` | Collect external PR or MR evidence. |
| `ergora review import-preflight` | [Review materials](../review/materials.md) | Import an existing `preflight` report. |
| `ergora review report` | `--source-kind`, `--source-sha256`, `--manifest`, `--manifest-digest`, `--runs` | Use the [original reviewer results](../review/invoke-and-aggregate.md) to `aggregate` findings. |
| `ergora review inspect DIR` | `--sha256`, `--full` | Verify a local packet or external bundle offline. Pin the outer digest. Request full material with `--full`. |
| `ergora review manual` | `prepare-input`, `verify-input`, `run-input`, `prepare-graph-task`, `prepare-finding` | Bind individual reviewer inputs to verified sources and prepare finding validation. |
| `ergora review prepare` | `PROJECT_DIR --from-plan DIR --slice s0001 [--plan-sha256 SHA256] --requirements FILE --directory NEW_DIR` | Verify the plan against local commits and freeze one slice with a shared map. |
| `ergora review bundle-slices` | `--plan DIR --slice-result FILE --output NEW_DIR` | Repeat `--slice-result` per result. Check missing slices before an independent [`ergora-subsystem-audit`](../review/materials.md#cross-slice-audit). |
| `ergora workflow plumbing handoff` | `verify`, `read` | Check and inspect structured handoff packets by SHA-256 |
| `ergora workflow plumbing retrospective` | `prepare`, `check`, `export` | Use these names for Skill candidates. Append `-memory` or `-workflow` to each verb for other candidates. |
| `ergora workflow plumbing retrospective observe` | `PROJECT --run ID --snapshot DIGEST --suite FILE --endpoint URL --wall-share FRACTION --cost-share FRACTION` | Request one bounded hypothesis from a completed run. |
| `ergora workflow plumbing retrospective verify` | `PROJECT --proposal DIGEST --suite FILE --expected-best DIGEST` | Replay both immutable workflows and record the selection. [Observer and replay](../improvement/retrospectives.md) |
| `ergora workflow plumbing retrospective ablate` | `--suite FILE --archive FILE --archive-sha256 DIGEST` | Grade a pinned paired replay archive offline. |
| `ergora project memory` | `list`, `catalog`, `search`, `save`, `history`, `delete`, `restore`, `shared` | Store and retrieve project memory in SQLite |
| `ergora project skill` | `import`, `list`, `export`, `adopt`, `activate`, `deactivate`, `rollback` | [Manage project Skills](../improvement/skills-and-evaluation.md). Activation changes selection of the current head. Adoption uses compared evaluation runs. |
| `ergora workflow plumbing evaluation` | `register`, `run`, `list`, `show`, `compare` | Run paired evaluation suites and compare candidate metrics |
| `ergora project research` | `run`, `query`, `list`, `show`, `cancel`, `proposal`, `review` | Collect bounded explicit-URL source snapshots and review proposals |

Read [Review materials](../review/materials.md) and [Improvement workflow](../improvement/workflow.md).

## 8. Read-only experiment reports

| Command | What to look for |
|---|---|
| `ergora exp telemetry` | Compare completion rates, elapsed time, token use, retries and automatic passive five-surface telemetry (`surfaces`) by workflow and input size. |
| `ergora exp audit` | Find tool error bursts, permission denials across run statuses, grants with no observed use and incomplete receipts. |
| `ergora exp trajectories` | Follow individual runs, including successes, with Search-Path lineage, alternatives, rejected candidates, waits, debits, review/landing outcomes, surface coverage and optional `--html FILE` static export. |
| `ergora session next RUN_ID` | Project live run fence, phase, permitted actions, pending gate, original operation, remaining grants and safe `next_command` (read-only; supports `--json`). |

All three `ergora exp` report commands read existing state without starting work or changing permissions. Filter with `--project PROJECT` and `--workflow ID` before selecting the most recently updated runs. Set the run count with `--window N` or its alias `--limit N` (1–1000, default 50). Repeat `--extra-home PATH` to include other existing homes in the same window. Each project and run ID counts once, using the most recently updated copy. The default output is YAML. Use `--json` for scripts. Pass `--html FILE` to `ergora exp trajectories` (alone or with `--json`) to atomically export the bounded Search-Path projection into a self-contained static escaped HTML dashboard under a strict script-free Content Security Policy (`default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'`); exports reject symlink targets or symlinked parent directories (using directory-descriptor-pinned replacement on POSIX), disclose partial/truncated windows when the bounded API clips rows or sub-lists, and carry `execution_authorized=false`.

```bash
ergora session next RUN_ID --json
ergora exp telemetry --project demo --workflow ergora-dev-loop --window 30 --json
ergora exp audit --project demo --limit 10
ergora exp trajectories --project demo --window 5 --json --html ./search-path.html
```

`ergora session next RUN_ID` is strictly read-only, snapshot-checked against both `fencing_epoch` and `latest_seq`, and bound to the existing Autopilot run ID without creating a new session ID, SQLite table, or schema version (`SCHEMA_VERSION = 3`). It separates directly executable `action_commands` from `input_required_actions`, accounts for live wall/tool-clock, active sprint, and shot grants, and omits free-text gate diagnostics from gate summaries. For reproducible wheel builds and verified local or SSH rollouts (`UV_LINK_MODE=copy`, `MULTI_NLINK=0`, isolated `python -I` site-packages origin and wheel `RECORD` checks, `ergora doctor`, and dynamic preset installation into a writable `--home`), see the [upgrade guide](../install/upgrades.md) and the stdlib-only helper `scripts/ci/release_deploy.py` (`--build` requires `git` and Python `build`/`setuptools`/`wheel`; `--install-local` and `--ssh` require `uv`, a writable state home, and OpenSSH SFTP `scp`/`ssh` for remote staging).

`exp telemetry` normalizes `input_tokens` / `total_input_tokens`, `uncached_input_tokens`, `cached_input_tokens`, and `cache_write_tokens` across providers using `cache_included_in_input`, and includes completed execution spans for `awaiting_acceptance` runs in `wall_s`. `exp audit` and `exp failures` report command signatures (including GPU OOMs and collective errors) and terminal provider rejections with line numbers in the attempt’s `stdout.txt`; `exp audit` also reports `compaction_events` per leaf and `active_runs` snapshots for non-terminal runs. `compaction_events` is provider-dependent: Pi emits `compaction_end` and Claude Code emits `system/compact_boundary`, while `codex exec --json` (v0.177.3) does not emit a JSON compaction event—so `0` on Codex indicates unobserved compaction telemetry rather than guaranteed zero compactions. When a frozen input cannot be reconstructed, `reconstruction_warnings` counts affected attempts. Independently verified telemetry remains visible for observation only. A missing measurement appears as `null`. A grant can go unobserved when a branch never ran or a receipt is incomplete. If the report shows `truncated: true`, narrow the selection.

## 9. Experiment feedback and verification

| Decision | Commands |
|---|---|
| Locate the run and compare evidence | `ergora exp list`, `show`, `failures`, `diff`, `read`, `inspect` |
| Attribute a result and check recurrence | `ergora exp feedback`, `dismiss`, `triage`, `assess` |
| Inspect a proposed change | `ergora exp decisions`, `history` |
| Verify and recover evidence | `ergora exp verify`, `receipt`, `reconcile` |
| Change local selection | `ergora exp adopt`, `revert` |
| Follow an evaluation | `ergora exp eval` with `schedule`, `observe`, `adjudicate` or `summary` |

For adoption, supply `--id`, `--expected-revision`, `--selected-digest` and `--verification` to `ergora exp adopt`. Inspect the verdict before explicitly approving with `--approve`. Recover a signed receipt with `ergora exp receipt` before considering a retry.

Choose a target with a stable `kind` and `id`. The kinds are `workflow`, `agent`, `skill` and `file`. For a bundle, use the incumbent tree digest from the admitted witnesses. Supply directories to `exp verify` and repeat `--dep DIR` for unpublished dependencies. Each phase receives a fresh copy, exact dependency pins under `ERGORA_VERIFY_DEPS_DIR` and a writable output directory. The signed inventory preserves empty directories and executable bits. Verification requires Linux Landlock. The verifier must be independent and trusted. Approval and rollback change local custody only. Check the returned activation instructions before selecting a new definition.

`exp assess` checks actual dispatch and delivery. A declared digest or an unread indexed Skill cannot establish exposure. Host code needs a runtime witness. Clean producer waits remain pending. A required objection after the final producer round may indicate non-convergence. A review-only objection can be a successful result.

Use `ergora exp feedback RUN --project PROJECT --kind false_approval --defect-class missing_check --leaf root/audit --evidence-file regression.txt --summary "Regression reproduced"` for a verified approval. Alternatives include `--evidence-run RUN` for a distinct settled oracle or `--evidence-commit SHA` for an existing project commit. Feedback records the operator's attribution. The host verifies the source, verdict and snapshot. Two distinct runs can establish recurrence. Reinspect after adding evidence or advancing a checkpoint.

After confirming exposure on the selected leaf, `exp assess` counts an exact target recurrence even if the failure occurred on a different leaf. For example, an intervention on `root/write` can target a failure on `root/audit`. Unrelated failures on other leaves stay out of scope. A confirmed recurrence counts while a producer awaits acceptance. The wait contributes no completion. If the wall budget runs out before launch, completed siblings still count during the pause and after abort. A verified failure before reservation creates no attempt. A reserved attempt that never launched contributes no exposure.

Notes, checkpoint edits that leave the run paused and host check receipts preserve feedback. When either the target or the evidence run advances through a retry, a new round or a decision, the old observation becomes inactive. You can submit fresh evidence for the same observation. The append-only limit counts all stored rows. Duplicate submissions recheck the stored evidence. Commit evidence requires a full lowercase object ID in the project repository’s hash format.

`exp verify` checks dependencies, incumbent identity and receipt size before publishing replay blobs. Both `exp receipt` and `exp adopt --approve` reject a damaged dependency member without changing the revision or selection. Restoring its original bytes makes the same signed receipt usable again. If a project Skill shares its digest with an embedded copy, revise the parent definition. For project imports, the source directory name must match the Skill name.

Use `ergora exp verify --id "$id" --expected-revision "$revision" --verifier check.py --before incumbent.py --after candidate.py --delta-cost 0 --reported-cost-complete --out receipt.json` to save a signed receipt. This example assumes complete accounting and zero incremental cost. The verifier receives a frozen file path followed by `replay` or `control`. It must exit 1 without diagnostics for the reproduced failure and 0 for both candidate checks. The host pins the artifacts and signed receipt in the local store. Python isolated mode and process cleanup do not provide an OS sandbox. Protect the state directory and keep verifier ownership separate from candidate authorship.

Verification emits signed JSON including the verdict. To recover a pending receipt, get the current revision from `ergora exp decisions` and run `ergora exp receipt --id "$id" --expected-revision "$revision" --out receipt.json`. A different existing file is never replaced.

## Project native sessions

To keep an ordinary native development conversation, open “Project Sessions / Run Agent” on the project overview. Select a historical session and enter the next prompt. The view shows the original role, repository, backend, sandbox, model and continuation availability. A new session chooses its role, optional template artifacts, Skills, memory query and trusted native configuration once. Subsequent turns use the frozen settings and materials. This path retains the role's native workspace permissions and does not create a Development Task or candidate approval. The persistent interface selects Codex on Linux/WSL2; unsupported configurations fail visibly. Actual native execution and resume must be validated with the selected CLI and provider.

```bash
ergora workflow plumbing agent run my-project implementer --prompt develop.md --session-intent BIRTH_INTENT --revision CURRENT_REVISION --codex-config native.toml
ergora workflow plumbing agent sessions my-project
ergora workflow plumbing agent sessions my-project --intent BIRTH_INTENT
ergora workflow plumbing agent session my-project SESSION_ID
ergora workflow plumbing agent continue my-project SESSION_ID --parent LATEST_RUN_ID --prompt next.md --revision CURRENT_REVISION --intent TURN_INTENT
ergora workflow plumbing agent continuation-receipt my-project SESSION_ID --parent LATEST_RUN_ID --intent TURN_INTENT
ergora workflow plumbing agent stop my-project SESSION_ID --run EXACT_RUN_ID --intent STOP_INTENT
```

Choose a stable, unique intent for each explicit operation. List and inspect pages accept `--after` and `--limit`; follow their `next_after` manually. After a lost response, retain the original intent and inspect the exact original session/turn before submitting any new work. `ergora workflow plumbing agent sessions PROJECT --intent BIRTH_INTENT` observes the original birth intent without invoking an Agent. The console retains unresolved requests in this browser tab's session storage and offers “Inspect original operation”; it never automatically resends them. `stop_requested`, notification delivery and confirmed process cleanup are separate facts. A turn can continue only when the domain reports `can_continue`; changed configuration or missing cleanup evidence remains visibly blocked. Normal source and HEAD edits are part of development.

Use `--wait-for-slot --timeout SECONDS` on `ergora workflow plumbing agent continue` to wait in the foreground when the selected parent still holds the session slot. The wait and the new turn share the timeout. The command reconciles an already reserved intent at entry and after acquiring the slot. Supply the current project revision for a new turn. The original session retains its frozen context across updates to unrelated bindings. An effective change to its role binding or project registration requires a new session, including when a changed setting is later restored. Each admitted turn records its selected project revision. Keep the caller running for the wait, and use the exact continuation receipt to reconcile an interrupted call or inspect a concurrent reservation.

For a continuation, the receipt command and Console read one exact original turn using its session, parent and intent. `dispatch` reports `unrecorded` when neither the request packet nor the reservation is visible, `reserved` when the original reservation exists, `attempted` when the original dispatch attempt exists, and `accepted` when its supervision process has accepted the request. An accepted receipt can be read after the process exits. Missing or damaged dispatch evidence is reported as `incomplete` with its reason. An original request packet with no verified reservation reports `incomplete` and `run: null`. The Console keeps that intent pending. Further submission of that intent is refused while the partial evidence persists. A recorded `run` independently reports live or final outcome evidence, or an unknown outcome. An `unrecorded` response can race the original request, so retain the original intent and observe again. The read-only endpoint is `GET /api/projects/ID/agent-sessions/SESSION_ID/continuations/TURN_INTENT?parent_run_id=LATEST_RUN_ID`.

On Linux/WSL2 the same receipt separately reports `native_start`. A successful local child launch records the original immutable request and owner. `running` means the original child identity is live at readback. `started` preserves verified historical launch evidence. `unrecorded` denotes no saved start receipt, including historical turns. A damaged or failed receipt reports `incomplete` while the original dispatch and outcome remain independently readable. Evidence publication runs separately from native cleanup and shares the original stop and deadline. These fields concern the local native Agent process.

The same HTTP operations are `GET /api/projects/ID/agent-sessions` (optional `intent_id`, `after`, `limit`), `GET /api/projects/ID/agent-sessions/SESSION_ID`, and POST `.../continue` or `.../stop`. A continue body contains only `parent_run_id`, `prompt`, `expected_revision`, `intent_id` and optional `timeout`. A stop body contains `run_id` and `intent_id`. Starting a persistent session uses the existing `POST .../agent-runs` with `session_intent`, `expected_revision` and a one-time `codex_config` source. Mutations retain the same-origin and `X-Ergora-Request: 1` contract. Existing single-use run/output history remains readable.

To deliver one fixed-check result to a new plain-text reviewer session on Linux/WSL2, select a `codex` reviewer binding with a read-only sandbox and a versioned Codex CLI that supports App Server. Freeze an authorized provider in `--codex-config` with `wire_api = "responses"` and `requires_openai_auth = false`. The App Server starts in a fresh private native home and receives any credentials through the selected provider's environment references. The installed validation used a controlled local loopback provider.

Save a JSON locator with exactly `operation_id`, `request_file_sha256`, `job_sha256` and `candidate_sha` from `ergora workflow plumbing candidate-check status PROJECT OPERATION_ID` in the same control home. Before session birth, Ergora verifies that the existing original Job is still `queued` or `attempted` and has no STOP fence. Its passing result and confirmed cleanup can supply one notice to the original active thread and turn. The session's original deadline and STOP fence the notice. The Job retains its own executor and STOP. [registered candidate checks](../development/run-and-recover.md)

```bash
ergora workflow plumbing agent run PROJECT reviewer --prompt FILE --session-intent INTENT \
  --revision REV --codex-config FILE --active-fixed-check LOCATOR
```

Use `ergora workflow plumbing agent sessions PROJECT --intent INTENT` to locate the original session and `ergora workflow plumbing agent session PROJECT SESSION_ID` to read `active_fixed_check` on its original turn. `status: delivered` with `native_item_id` verifies the original native item against the frozen thread, turn, client ID and payload. `rpc_acknowledged: true` can still accompany `status: unresolved`. For an unresolved notice, keep the original intent and reread that turn. A second submission cannot send the same attempted notice again. To stop the active turn from another shell, use `ergora workflow plumbing agent stop PROJECT SESSION_ID --run EXACT_RUN_ID --intent STOP_INTENT`.

Pages and CLI share persistent project state. Refresh the revision before retrying a conflicting edit. Check the original Agent Run and its evidence before making a separate approval decision.
