# Graph execution and experiment operations

English · [简体中文](../zh-CN/delivery/graph-execution.md) · [Current plan](../PLAN.md)

This record describes the implementations and checks at the revisions cited below. For the current Job and graph interfaces, see the [module map](../architecture/module-map.md).

## Review fault tolerance

The [review guide](../review/invoke-and-aggregate.md#recheck-earlier-objections) covers packet identity, reviewer ownership and joint decisions. Compilation binds each contract to the declaring workflow’s direct Agents. Single-axis replies can omit the axis and P2 findings can omit a fix. A new packet can provide more evidence for the same commit.

The [recovery guide](../operations/autopilot.md#route-and-recover-review-leaves) distinguishes a malformed reply from a failed attempt. The CLI and standalone report can preview a fenced response or an invalid byte escape in prose. Only original, valid replies can produce ledger observations with source spans. A same-round retry keeps healthy siblings, audited decisions and the remaining time budget. Replay checks each replaced attempt, including attempts retained across a selective revision.

Exact location hints list active blockers. The decision names each finding explicitly. Receipt verification precedes expansion into individual records. Approval preserves the independent verdicts. The CLI, run list, Supervisor, TUI, web console and handoff views show review results separately from run status. The sealed handoff and acceptance report carry no new outcome fields.

Before a retry clears the decision card, the coordinator checks dispatch counts, original dispatch and completion pairs, and retained attempt IDs against the journal at the saved run epoch. A driver that observes a newer epoch rechecks the running state before dispatch. Only the native runner can replace a review in that round.

Quota, budget and transport interruptions preserve the pending review diagnostic. Retrying a failed replacement supersedes that diagnostic. Completing the leaf clears it.

After a driver exits, recovery commits the completed node, removes its in-flight reservation and records the completion event in one transaction. Before automatic acceptance, the scheduler replays the review journal. When it reacquires the lock, it checks canonical SHA-256 digests of the ordered events and complete native Agent records, including discarded attempts.

Incident views account for replaced attempts at a human checkpoint and after an abort. Replay matches a retained attempt’s dispatch and completion to its original round, input, output and verdict. If a revision or rollback interrupts a retry, the coordinator, incident and handoff readers check the pending node in the partial archive against the checkpoint and the decision that opened the next round.

The coordinator checks the engineering review journal before a decision other than abort or a checkpoint edit that releases a pending card. It checks even when the saved history lists no retries. Handoff export, inspection and listing verify the journal and reopen discarded review receipts, including Task MCP scope evidence. Automatic and manual acceptance, receipt replay and status views check every contracted Agent’s reply. Only reviewers vote. A contradictory pending decision prevents status views from showing approval.

Linux source checks passed 987 tests across 11 suites and 251 additional tests covering review packets, provenance and recovery. Regressions cover mixed roles, interrupted recovery and publication, changes to native records and same-length journal edits after verification, and revision or rollback between replacements. Provider commands use local substitutes. Live model quality and platform qualification remain separate.

## Tiered engineering review

The [review selection guide](../review/invoke-and-aggregate.md#choose-the-engineering-review-tier) describes the three controls. The seven-preset catalog retains the full root. The compact and triaged workflows share the engineering response contract. Full reviews start four specialists directly. Opt-in triage uses `gemini-4-neon-xhigh` with `xhigh` effort and a matching invocation minimum. The implementer records a pre-handoff self-check. The frozen packet precedes the reviewer manifest.

Local provider substitutes exercised early exit, blocker graduation, active-axis rotation, chained carry, receipt tampering and handoff replay. The nine selected Linux suites passed all 761 tests with five pytest workers, including 30 tier and lifecycle tests. The architecture checks found no directory or module cycles. Full Pyright, Ruff, preset synchronization and both generated code maps passed. Under the previous automatic triage policy, a separate 501-line Git change selected five, four and two reviewers under automatic selection, disabled triage and forced small review respectively. Live provider quality, latency and prompt-cache savings remain unmeasured.

The baseline produced 80 diagnostics in a full Pyright run. Installing the missing optional packages and correcting fixture types cleared them without changing the gates. Initial regression runs exposed missing reviewer identities and roles in three fixture builders. The corrected fixtures exercise the same ownership and handoff checks. Independent review caught header-like changes inside hunks, unassignable triage blockers, repeated specialist dispatch and missing historical attempts after revision.

After rebasing onto Step 8A (`6e1b3bf5`), all 11 Agent leaves across the full, compact and triaged workflows compiled with `engineering-review-v1`. The report author retained `evidence-report-v1`. The four specialist references in the triaged workflow matched the full workflow by version and digest. Preset synchronization, both code maps, Ruff and Pyright passed. The merged English plan initially exceeded its 16,000-byte limit by 160 bytes. Both plans were shortened and the size check passed.

### R3 sign-off fixes

Standalone reports match the compiled root against the bundled catalog by ID, version and digest. Compact reviews accept canonical axes and reject paired leaf names. The test fork retains the shipped ID and version with a different digest. Human status identifies the original reviewer, axis and attempt on transferred dispositions. A malformed surrogate in one axis leaves the valid findings readable.

Admission rejects engineering review responses as metric feedback and prevents triage from skipping a required revision source or target. Targeted review keeps the revision target active. Replay checks the saved loop routing against the original admission.

Recovery scans all completed leaves and rebuilds the cursor. A saved approval requires a matching decision for that leaf and result. The recovery tests advance the cursor past triage, set an unsupported approval marker and change a before decision to an after decision. Edits scheduled for the next round still leave consumed results alone.

The two initial regression runs reproduced 12 failures and passed five cases. The first focused rerun passed 51 cases and flagged one fixture expression in Ruff. Reusing the full reviewer set cleared the diagnostic. All 52 focused checks then passed.

Five workers passed all 1,282 tests in the nine selected Linux source suites with no skips. Preset synchronization, both code maps, Ruff and whitespace checks passed. Pyright reported zero errors and warnings. The module, directory and package graphs were acyclic, with zero cross-package private imports. Governance baselines were unchanged. Live provider performance remains unmeasured.

#### R3 Sibling Sweep

The three searches covered 24 lines for report identity, receipts and display, 32 for checkpoints, decisions and recovery, and 84 for loop controls, topology and targeted selection. The additional runs passed 23 cases across review, web checkpoints, metric feedback and route selection, plus three storage and recovery cases. These counts overlap the focused and integration checks.

Standalone reports still require direct root task inputs. A specialist that depends on triage cannot run independently. The same checkpoint predicate now governs backfill, recovery and edits to completed leaves.

```sh
git grep -nE 'interpret_leaf\(|findings\.engineering_leaf\(|findings\.triaged\(|tiering\.bundled\(|display_sources\(|_finding_leaf_label\(|displayable\(|review_requests\.report\(' -- 'src/ergora/*.py'
git grep -nE 'after_approved_round|needs_after_checkpoint\(|sync_cursor\(|_pending_after\(|checkpoint_scope\(|verify_decision_history\(' -- src/ergora/autopilot
git grep -nE 'feedback_node|revise_from|revise_routes|control_bindings\(|targeted_plan\(' -- src/ergora/autopilot src/ergora/definitions/graph_contracts.py
```

### R2 swapped review fixes

The initial focused run passed 80 cases and failed 14. It reproduced the missed after-checkpoint under two settings, both compact escalation failures and the omission of a feedback reviewer. The new recovery tests interrupt the run after the triage result commits. With `after` or `both`, recovery now requests the remaining approval before final acceptance and preserves the original attempt. A revision clears the previous stop reason.

The ledger records specialist routing only for bundled rounds in histories involving a paired or triage reviewer. On escalation, all four specialists verified their assigned blockers with the original IDs. The two routes used an automatic selection after editing `tests/pyproject.toml` and an explicit full review after a test edit. Custom reviewers keep their own axes, rotation and ownership. Admission and replay retain the loop feedback reviewer. Preset and workflow ID pins reject conflicting selections.

The complexity gate flagged the tier selector and CLI grouping. Separate functions now select the inherited tier and format a finding source. The focused rerun passed all 96 tier tests and both governance checks.

The first ten-suite run passed 1,319 tests and failed two exact-size checks. Recording a flag on every round added two JSON values to full reviews. Restricting the flag to histories that need transfers preserves the original size limits.

Both original size assertions passed alongside all 96 tier tests. Five workers then passed all 1,322 tests in the ten selected Linux source suites with no skips. Ruff, Pyright, preset synchronization, both code maps and whitespace checks passed. Module, directory and package dependencies were acyclic, with zero cross-package private imports. All governance baselines stayed unchanged. Live provider performance remains unmeasured.

#### R2 Sibling Sweep

The two searches matched 39 and 50 lines. The first compared live settlement with recovery, all three round transitions, dispatch, receipt verification and handoff. The second compared full, paired, triaged and custom review across selection, rotation, prompts, ledger replay and human status. CLI and HTTP rejection tests run separately. Extension now shares the revision reset. No other affected callers were found.

```sh
git grep -nE 'triage_short_circuit\(|_settle_terminal_leaves\(|begin_next_round\(|feedback_node|active_manifest_leaves\(|_verify_manifest_leaf_binding\(|triage_rejected\(|_has_revision_producer\(' -- src/ergora/autopilot
git grep -nE 'TRIAGE_LEAF|COMPACT_LEAVES|ALLOWED_AXES_BY_LEAF_ID|effective_owner\(|blocker_owners\(|target_owners=|workflow_version|finding_sources|rotate_review_models\(' -- src/ergora/{autopilot,review,interfaces}
```

### R1 four-axis fixes

The first regression run reproduced configuration paths classified as tests, invalid triage axes, incomplete owner acceptance and mismatched leaf counts during extension. The first governance run flagged five new complexity violations. The fixes share one executed selection across acceptance, owner reservations, revision and replay. Resuming after triage commits preserves its receipt and creates one pending decision. The incident view now applies authenticated decisions before counting unresolved blockers.

Reuse checks the frozen workflow digest, reviewer reference, response contract and review requirement. A leaf Skill, checkpoint or projection requires dispatch. Codex and Antigravity command substitutes captured identical UTF-8 bytes through the final packet attachment before backend-specific advice. These checks do not measure live cache behavior.

The first integration run found two large-ledger failures. Repeating identity fields per observation pushed one round past the 100,000-value boundary. Admission now pins the prior manifest contract once per run. Both original size assertions and all 76 tier tests passed in the focused rerun.

The first test command could not collect `tests/test_tui.py`. The baseline and Linux CI list use `tests/test_ui_cli_tui.py`. With that path, five workers ran 16 source suites. They passed 2,019 tests and skipped eight requiring separate ForgeKernel, Forge or mini-swe-agent installations. The additional Autopilot web and console, archive and quota provenance suites passed 182 tests. Ruff, Pyright, preset sync, both code maps and whitespace checks passed. The directory, module and package graphs were acyclic with zero cross-package private imports. Governance limits were unchanged.

#### R1 Sibling Sweep

The searches below found 39 and 32 matches. The comparison covered the full, compact and triaged workflows. Admission, scheduling, settlement, history, owner receipts, observation and both handoff types use the same selection checks. CLI, HTTP, TUI, supervisor, stream and console views were compared for omitted decisions and workflow identities. Only the ledger defines the triage path. The other path classifiers serve hygiene, inventory and offline analysis and cannot authorize reuse. These unchanged callers are `slice_metrics.py:187`, `compaction_index.py:194,304,330`, `hotspots.py:430`, `hygiene.py:252–253,607,655`, `partitions.py:360` and `topology.py:556`. No further dispatch or replay gaps were found.

```sh
git grep -nE 'report_leaves\(|triage_short_circuited|skipped_by_triage|carried_review_axes|prior_review_contract|review_contract\(|root/triage' -- src/ergora/{autopilot,review,interfaces} src/ergora/data/console/autopilot.js
git grep -nE '_review_category\(|classify_change_path\(|head_changes\(|workflow_label\(|text_for_backend\(|select_targeted_re_review\(|active_manifest_leaves\(' -- src/ergora/{autopilot,review,interfaces}
```

### Sibling Sweep

The two searches below returned 13 and 10 matches respectively. Comparing the full, paired and triaged workflows revealed that dispatch, admission and handoff each needed the same check for omitted reviewers. History, incident and completion readers now check the executed verdicts. Both handoff payloads preserve the original review fields. CLI, HTTP, profiles and start options expose all three controls. No unresolved sibling was found.

```sh
rg -n 'verify_report_reviewer_verdicts\(|active_manifest_leaves\(|review_targeted_full|review_tier_selected|triage_short_circuit\(' src/ergora/{autopilot,review} -g '*.py'
rg -n 'REVIEW_OPTIONS|review_tier|triage_prepass|re_review_mode' src/ergora/{autopilot/{coordination/engine,policy/{_types,profiles}},interfaces/{terminal/autopilot_cli,http/autopilot_http}}.py
```

## Typed incident custody

Serial integration on Linux passed 565 source tests for Step 4C, 387 for Step 5A with four Windows-only skips, and 378 for Step 5B-1. The Step 5B-2 custody hardening suite passed 39 tests. Replay tests count actual calls within confinement. File targets retain signed snapshots and bundles retain import paths.

Two integration regressions have focused checks. A completed run without valid feedback cannot establish that a quality escape was resolved. A 61,440-byte proposal for an agent with long paths exceeded 64 KiB on rollback after assessment. Removing expired lease details and duplicate source paths from the reverted record lets the decisions list return the full 2,048-byte reason. The original signed receipt remains available by digest.

Choose a target with a stable `kind` and `id`. The kinds are `workflow`, `agent`, `skill` and `file`. For a bundle, use the incumbent tree digest from the admitted witnesses. Supply directories to `exp verify` and repeat `--dep DIR` for unpublished dependencies. Each phase receives a fresh copy, exact dependency pins under `ERGORA_VERIFY_DEPS_DIR` and a writable output directory. The signed inventory preserves empty directories and executable bits. Verification requires Linux Landlock. The verifier must be independent and trusted. Approval and rollback change local custody only. Check the returned activation instructions before selecting a new definition.

`exp assess` checks actual dispatch and delivery. A declared digest or an unread indexed Skill cannot establish exposure. Host code needs a runtime witness. Clean producer waits remain pending. A required objection after the final producer round may indicate non-convergence. A review-only objection can be a successful result.

Use `ergora exp feedback RUN --project PROJECT --kind false_approval --defect-class missing_check --leaf root/audit --evidence-file regression.txt --summary "Regression reproduced"` for a verified approval. Alternatives include `--evidence-run RUN` for a distinct settled oracle or `--evidence-commit SHA` for an existing project commit. Feedback records the operator's attribution. The host verifies the source, verdict and snapshot. Two distinct runs can establish recurrence. Reinspect after adding evidence or advancing a checkpoint.

After confirming exposure on the selected leaf, `exp assess` counts an exact target recurrence even if the failure occurred on a different leaf. For example, an intervention on `root/write` can target a failure on `root/audit`. Unrelated failures on other leaves stay out of scope. A confirmed recurrence counts while a producer awaits acceptance. The wait contributes no completion. If the wall budget runs out before launch, completed siblings still count during the pause and after abort. A verified failure before reservation creates no attempt. A reserved attempt that never launched contributes no exposure.

Notes, checkpoint edits that leave the run paused and host check receipts preserve feedback. When either the target or the evidence run advances through a retry, a new round or a decision, the old observation becomes inactive. You can submit fresh evidence for the same observation. The append-only limit counts all stored rows. Duplicate submissions recheck the stored evidence. Commit evidence requires a full lowercase object ID in the project repository’s hash format.

`exp verify` checks dependencies, incumbent identity and receipt size before publishing replay blobs. Both `exp receipt` and `exp adopt --approve` reject a damaged dependency member without changing the revision or selection. Restoring its original bytes makes the same signed receipt usable again. If a project Skill shares its digest with an embedded copy, revise the parent definition. For project imports, the source directory name must match the Skill name.

Only the current round determines whether the operator tightened the limit. The 85 ms advisory uses indexed events in one SQLite snapshot. Use `exp failures` or `exp inspect` for quality incidents that require live receipt or Git checks.

The nine local R4 suites passed 616 cases. The five incident and experience suites passed 149, Task MCP passed 246 and the three governance, architecture and preset suites passed 221. The incident tests include a native reviewer retry that checks result, timing and prompt hashes before retry, after recovery and after approval. The quota cancellation test checks the sibling’s original attempt ID at pause and after abort. Local providers supplied the responses. Live models, native Windows and the original laboratory repositories remain unverified.

Dispatch counts span rounds. Assessment checks each round’s events to distinguish a timeout before reservation from an attempt reserved but never launched. A dispatched transport retry must still respect both original deadlines. A workspace writer may lack a capture receipt only when the observer verifies that it never launched and finds no capture evidence. A second quota pause or a later abort preserves authenticated attempts. Unknown usage stays unknown and cannot supply the retry cost required for lessons.

If a workflow or dependency is unavailable, activation guidance gives the reason and omits the configuration. Feedback evidence and review ranges share Git commit validation. Each observer read binds frozen leaves once. The integrated observer matches positive reads under the full indexed Skill prefix across completed and interrupted attempts.

Two storage reliability failures reproduced outside the R4 selection when the observer read partial node records. An intermediate check caught a change to the missing receipt diagnostic across seven run states. The full rerun followed restoration of that diagnostic.

The eleven local R5 suites passed 782 cases. Incident and experience suites passed 155, Task MCP passed 246, governance, architecture and presets passed 221, storage reliability passed 51 and the workspace loop passed 109. Local providers supplied the responses. Live models, native Windows and the original laboratory repositories remain unverified.

Before the fixes, adding a note changed feedback identity or blocked reads, a prelaunch timeout hid a completed sibling and two rejected verifications added five blobs. Earlier checks also exposed an isolated import mismatch and missing provider metering in the retry fixture. The test environment binds isolated interpreters to the current source and the fixture supplies usage events. Ruff, extended complexity, Pyright, both source maps and preset synchronization passed. SQLite remains at schema version 2.

The twelve local R6 suites passed 848 cases. Incident and experience suites passed 160, Task MCP passed 246, governance, architecture and presets passed 221, storage reliability passed 51, the workspace loop passed 109 and Mode B passed 61.

The observer checks the current round for a pause or sibling failure after a leaf reopens. Completed work still counts when a retry lacks time to start or the host refuses a writer lock. A host refusal must match the recorded error and creates no provider lesson. The observer checks each writer attempt even after a retry replaces it. Unlaunched and externally suspended attempts must have no final report, receipt or outcome journal. After an external wait, the resumed writer captures the carried evidence.

Three Mode B tests lost usage data when the fixture changed. They now pass usage directly. With an approving reviewer, a failed workspace acceptance command produced `quality_non_convergence` and counted as a failure. A passing command left the run pending. These local checks used provider fixtures and the host's Landlock ABI 1. At that time production required ABI 4 for acceptance commands. Live providers, native Windows and the original laboratory repositories remain unverified.

## Plan A round 10

### Review round storage

The swapped review of `f4921551` verified all ten round 9 findings and requested seven changes. The current implementation addresses those changes. The earlier candidate passed 510 full Autopilot and handoff cases and 63 archive cases.

SQLite stores one ordered `review_round_blob` reference per round in both `initial_context.prior_review` and `acceptance_report.review_ledger.rounds`. Each `review-rounds/round-<sha256>.json` holds the changes and metadata plus one `review_entry_blob` reference per reviewer. Observations live in `review-<sha256>.json`. The two adjudication lists use `review_adjudication_blob` references to `adj-<sha256>.json` in the same directory. Identical files are shared within the run. A reference contains only `schema_version` (1), `storage`, `blob_relpath` and `blob_sha256`. Writers sync the archive before SQLite commits. Readers reject inline headers and verify paths, regular files, canonical bytes and digests at both levels. Back up the run directory with the database.

Each file is limited to 2 MiB, 64 levels and 100,000 JSON values. Leaf verification includes effort, reviewer identity and route provenance in that check. A 2 MiB evidence string and a 96,017-value response that exceeded the tree limit after enrichment both produced `review_contract_gap`. With three 750,000-byte evidence strings and one malformed response, no temporary observations remained in `leaf_results`. All three cases reopened at acceptance and allowed abort.

Twenty rounds with 500 paths each kept the SQLite document below 16 KiB. A four-reviewer round with 108,201 values left 3,230 SQLite values at settlement and 3,238 after approval. The three-candidate case retained 128 decisions with 1,048,576 bytes of reasons and 4,220 SQLite values after approval. Follow-up prompts retain decision identifiers, disposition, the reason digest and UTF-8 excerpts of up to 240 bytes for the reason and 120 for the evidence reference. The full decisions remain bound by `history_sha256`. With 64 long decisions and one open P1, the original reviewer received a brief below 96 KiB and verified the blocker.

Only STOP defers strict round validation. With an active driver observing a detached local Job, STOP recorded `stop_requested` and cancelled the original UID before reporting `RoundHistoryError`. Scheduler substitutes verified tool and workspace cancellation for both driver states. Three additional original Job cancellation cases passed. Oversized handoff and evidence trees left no new files. The evidence test raised the smaller field byte limits to isolate the final tree check.

The table covers pre-commit Linux source tests with local Git, substitute providers and test sandbox policies. The first concurrent storage run reported 17 passes and one cleanup failure at a 0.4-second deadline. The table uses the isolated rerun with unchanged assertions. Selections overlap. A dash means parallel pytest omitted the deselection count. The measurement command repeats ten cases. Verify the committed candidate separately before merge. These checks exclude installation, production isolation and hosted CI.

| Pytest selection in command order | Passed | Skipped | Deselected |
|---|---:|---:|---:|
| Governance, presets, packets, metrics, experience and shared cases | 468 | 0 | 0 |
| RSI policy and memory | 368 | 0 | 0 |
| Autopilot | 90 | 0 | — |
| Handoff | 44 | 0 | 138 |
| Storage and sandbox | 18 | 0 | 35 |
| Checkpoint rollback with FastAPI and MCP | 28 | 0 | 0 |
| System Python rollback without FastAPI (two HTTP cases) or MCP (one handoff) | 25 | 3 | 0 |
| Quota and provenance | 60 | 0 | 0 |
| Workspace trials, timeouts, artifacts and repository views | 22 | 0 | — |
| Full Autopilot and handoff suites, including both filtered selections above | 515 | 0 | 0 |
| Round offload and recovery | 69 | 0 | 0 |

```bash
source .venv-dev/bin/activate
PYTHONPATH=src python3 scripts/dev/sync_presets.py --check
python3 scripts/dev/gen_code_map.py --check
ruff check src/ tests/
ruff check --select C901,PLR0911,PLR0912,PLR0913,PLR0915 src/ergora/autopilot/{_admission,_incident_projection,_rounds,handoff,_handoff_receipts,_acceptance,_agent_receipts,_receipt_inputs,_completion,_decisions,_events,_provenance,_records,_resolution_signals,_scheduler,_store,_task_context,engine,slice_metrics}.py src/ergora/{development/review/ledger,improvement/lessons,evidence/workspace,interfaces/autopilot_cli}.py
ruff check --preview --select C901,PLR0911,PLR0912,PLR0913,PLR0915 src/ergora/autopilot/{_admission,_incident_projection,_rounds,handoff,_handoff_receipts,_acceptance,_agent_receipts,_receipt_inputs,_completion,_decisions,_events,_provenance,_records,_resolution_signals,_scheduler,_store,_task_context,engine,slice_metrics}.py src/ergora/{development/review/ledger,improvement/lessons,evidence/workspace,interfaces/autopilot_cli}.py
pyright src/ergora
PYTHONPATH=src python3 - <<'PY'
import json
from pathlib import Path
from runpy import run_path
sloc = run_path("tests/test_architecture_boundaries.py")["_sloc"]
caps = json.loads(Path("tests/architecture/sloc_ratchet.json").read_bytes())
names = "engine observer_input _agent_receipts _receipt_inputs _acceptance _completion _provenance _records _scheduler _rounds _store handoff _handoff_receipts _owner_receipts _task_context"
paths = [f"autopilot/{name}.py" for name in names.split()]
for path in paths + ["interfaces/autopilot_cli.py", "development/review/ledger.py", "improvement/lessons.py", "evidence/workspace.py"]:
    size = sloc((Path("src/ergora") / path).read_text())
    print(path, size, caps.get(path, 600))
    assert size <= caps.get(path, 600)
    if path == "autopilot/engine.py":
        assert size == 1682
    if path == "interfaces/autopilot_cli.py":
        assert size == 1190
    if path == "autopilot/_scheduler.py":
        assert size == 1937
print("docs/PLAN.md", Path("docs/PLAN.md").stat().st_size)
assert Path("docs/PLAN.md").stat().st_size <= 16000
PY
PYTHONPATH=src python3 -m pytest -q -n 8 tests/test_repo_governance.py tests/test_architecture_boundaries.py tests/test_presets.py tests/test_review_packets.py tests/test_slice_metrics_and_recovery.py tests/test_experience_lake_and_lessons.py tests/test_shared_cases.py
PYTHONPATH=src python3 -m pytest -q -n 8 tests/test_rsi_policy.py tests/test_memory.py
PYTHONPATH=src python3 -m pytest -q -n 6 tests/test_autopilot.py -k 'adjudicat or review or distill or decision or automatic_swap or compaction_advisory or fenced_run_writes'
PYTHONPATH=src python3 -m pytest -q tests/test_autopilot_handoff.py -k 'engineering_review_ledger or adjudicat or rotat or swap or non_owner or decision_replay or owner_decision_journal or committed_revision'
PYTHONPATH=src python3 -m pytest -q tests/test_autopilot_storage_reliability.py -k 'acceptance or sandbox or landlock'
PYTHONPATH=src python3 -m pytest -q -n 6 tests/test_checkpoint_rollback.py
PYTHONPATH=src /usr/bin/python3 -m pytest -q -rs -n 6 tests/test_checkpoint_rollback.py
PYTHONPATH=src python3 -m pytest -q -n 4 tests/test_quota_pause_and_provenance.py
PYTHONPATH=src python3 -m pytest -q -n 4 tests/test_stage2_workspace_loop.py -k 'trial_review or invalid_trial or timeout or artifact or repo_view'
PYTHONPATH=src python3 -m pytest -q -n 8 tests/test_autopilot.py tests/test_autopilot_handoff.py
PYTHONPATH=src python3 -m pytest -q tests/test_round_offload.py
PYTHONPATH=src python3 -m pytest -q tests/test_external_operations.py -k stop_cancels_original_detached_job
PYTHONPATH=src python3 -m pytest -q --log-cli-level=INFO tests/test_autopilot_handoff.py -k 'engineering_review_ledger_large_followup'
python3 - <<'PY'
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
with TemporaryDirectory(dir=".pytest_cache") as site:
    subprocess.run(["mkdocs", "build", "--strict", "--site-dir", site], check=True)
    for page in ("index.html", "zh-CN/index.html"):
        assert (Path(site) / page).is_file()
assert not Path(site).exists()
PY
```

**Sibling Sweep** found one conditional cleanup in acceptance. Handoff receipts already stripped observations. Comparing execution rounds, review rounds, reviewer entries and adjudications exposed inline headers and the missing leaf bound. Tool and workspace cancellation shared one early exit. Only the follow-up brief copied full decisions. Both baseline pages were stale and both publication guards lacked rejection tests. No other omissions surfaced.

```bash
git grep -nE 'review_observation|review_(round|entry|adjudication)_blob|_blob_bytes|check_document_tree|driver_is_active|refresh_(tool|workspace)_attempts|_brief_findings' -- src/ergora/autopilot src/ergora/development/review
git grep -nE '179 unchecked|178 unchecked|Autopilot (handoff|evidence packet) exceeds' -- docs/*/bundled-presets.md docs/zh-CN/delivery/bundled-presets.md tests
```

### Results before the round 10 review

At `f4921551`, SQLite still held round headers. The 108,201-value case stored 3,422 values at settlement and 3,430 after approval. The 128-decision case stored 4,540 after approval. The 99,901-value case produced a 487-value handoff. The original adjudication fixture failed after a reviewer rename and passed after the response used the new axis.

### Round 9 results

At `9801d155`, whole-round storage passed 505 full Autopilot and handoff cases and 42 archive cases. The one-citation follow-up held 3,236 SQLite values at settlement and 3,244 after approval. Rotated review verified all 11 round 8 findings and reported five distinct defects covered above.

### Round 8 fixes and verification

At `62a56790`, the 23-citation fixture reached 99,806 values. Adding 97 citations reached the 100,000-value waiting state and one more triggered rejection at 100,002. That check stopped before terminal decisions. The next review identified gaps in approval, abort, owner receipts, human leaf gates, measured adoption and dissent. The earlier ten selections included 502 full Autopilot and handoff cases.

## Project Skills and reviewer rotation

### Step 4 R3 remediation

Local regressions reproduced acceptance of edited completed and empty interrupted transcripts at the receipt verifier, lost Skill exposure after STOP or abandonment, colliding hotspot snapshots, eviction of a valid Skill and incorrect structured CLI errors. Replay now checks the saved transcript digest even without optional reads. Separate provider fixtures emit a wrong read output or a foreign nested conversation ID before sealing. Missing writer captures keep the incident incomplete while authenticated reads remain visible.

Admission copies hotspot bindings, syncs the snapshot parent and reuses each full digest within the run. It checks individual tree limits before reserving shared capacity. Start errors use the last stream format from the public command option reader.

All 931 Linux source cases passed across ten suites. An additional check with an isolated provider configuration confirmed that a 501-directory Skill left the valid Skill on all four reviewers, as in the 33-level regression. Code maps, presets, Ruff, Pyright and public content checks passed. The two existing wall grant complexity exceptions and the test hygiene baseline stayed unchanged. Providers were local substitutes. Hosted CI and rollout remain unverified.

#### Sibling Sweep

Compared all seven registered backends across completed, rejected, failed and waiting turns. Only Antigravity verifies native read outputs. The initial coverage check at `agents/runs.py:129` precedes persistence. Of the four registered workflow tools, only `review.hotspots` snapshots review packets. Indexed and eager Skills share the tree check used at `definitions/workflows.py:611` and `:628`. Explicit pins still fail on invalid trees. The CLI start path and command completion share argument consumption. No further affected siblings.

```bash
rg -n 'delivered_task_mcp_read_digests|verify_task_mcp_receipt\(|verified_failed_reads\(|interrupted_reads\(|_project_index_reads\(|_capture_expected\(' src/ergora/{agents,autopilot}
rg -n 'snapshot=|review\.hotspots|drop_last\(|max_directories=500, max_depth=32|_structured_start\(|completion\._|_consume_option_arguments\(' src/ergora/{autopilot,agents,development,definitions,interfaces}
```

### Step 4 R2 remediation

Task MCP now verifies dispatch identity, input inventory, grants, preflight and native audit through one path. Completed turns retain mandatory coverage checks. Interrupted Antigravity attempts only credit intact delivered reads. An existing transcript digest detects edits after exit. The observer merges those reads before evaluating lesson eligibility, including manual acceptance and external waits.

The first workspace pause test exposed a missing final capture while a writer still held its reservation. The observer now checks recorded captures and permits a pending capture during suspension and resumed dispatch. The test follows the original operation through resolution, a second invocation without rereading, and acceptance. Local provider substitutes also exercised exit before initialization, exit before delivery, a partial final line, and transcript changes before and after retry.

Admission pins the normalized backend allowlist and freezes the exact hotspot packet bytes under the run. Automatic Skills reserve shared capacity in priority order and release superseded staging directories on eviction. The initial capacity change lost the file-specific error detail. Restoring it passed all 40 workflow-package cases. Integration review extended the checks to priority across leaves, the active resumed writer, and abbreviated options on argument errors.

All 1,301 local Linux source cases passed across 14 suites, including 350 Autopilot, 25 optional reference, 246 Task MCP, 62 quota and 129 governance and architecture cases. Three parallel pytest processes warned while removing old temporary directories. All 257 affected cases passed again with separate temporary roots and no warnings. Another 11 command completion cases passed with the optional terminal dependency available. Both code maps, preset synchronization, Ruff, Pyright and public content checks passed. The test hygiene baseline stayed fixed. Four receipt complexity findings were removed. The two remaining wall grant exemptions cover unchanged functions. Live providers, hosted CI and deployment remain unverified.

#### Sibling Sweep

Compared all seven registered backends, seven preset roots, completed and interrupted Task MCP readers, live and recovered Jobs, indexed and eager selection, both inventory modes, and CLI, profile and HTTP admission. Only Antigravity checks native output digests. The shared fixes cover suspended attempts, quota fallback, tree eviction and deferred hotspot execution. The separate definition revision planner at `definitions/bundles.py:503` rejects invalid directory edits before inventory and never retries automatic Skill admission.

```bash
rg -n 'delivered_task_mcp_read_digests|optional_reads\(|verify_task_mcp_receipt\(|external_wait_recorded|_project_index_reads|_require_result\(' src/ergora/{agents,autopilot}
rg -n 'allowed_backends|control_bindings\(|BundleCapacityError|bundle exceeds|drop_last\(|packet\.json|review\.hotspots|_structured_start|_set_active\(' src/ergora/{autopilot,definitions,development,interfaces,storage}
```

### Step 4 R1 remediation

Project Skill imports reject unknown frontmatter keys. Existing heads without an activation field default to indexing. The CLI exposes revision checks for both activation changes. Admission counts distinct Skill trees against the complete manifest, applies backend restrictions to every Agent and lifts default concurrency only for independent read-only reviewers. HTTP follow-up accepts inline packets. Local worker controls survive command failure and recovery.

Initial regressions exposed stale expectations for empty reads and unavailable reviewer defaults. An incomplete delivery also showed that lesson metering could hide an authenticated read. The corrected observer checks frozen scope, audit identity and delivered bytes independently of lesson eligibility. Integration review extended this to a provider exiting before its terminal result and to external waits. Native substitutes exercised failure, retry without rereading, audit and scope mutation, and a second unread Skill. Provider success still requires full mandatory coverage.

Local Linux source validation passed 1,276 cases across 14 suites, including 345 Autopilot, 246 Task MCP, 163 Skill evaluation and 129 governance and architecture cases. Another 23 external-wait cases passed. Both code maps, preset synchronization, Ruff, complexity, Pyright and public-content checks passed. Hosted CI, deployment and live inference remain unverified.

#### Sibling Sweep

The two searches below covered successful, failed, retried and suspended attempts, local and Kubernetes Job paths, direct and recovered results, explicit and automatic routes, and CLI, profile and HTTP starts. They identified the empty-file assertion, suspended reads and fallback routing. The catalog check compared seven agent backends and seven presets. Only Antigravity requires matching native read outputs. No additional in-scope peers remain.

```bash
rg -n 'optional_references_read|_verify_task_mcp_common|_require_result\(|execution_controls|worker_warning\(' src/ergora/{agents,autopilot}
rg -n 'allowed_backends|swap_review_models|project_selector\(|\["activation"\]|bind_workflow_budget\(' src/ergora/{autopilot,definitions,interfaces}
```

### Initial implementation

[Autopilot](../operations/autopilot.md) freezes project Skill catalogs and complete trees per leaf. Verified Task MCP reads distinguish exposure from unread entries. Activation uses head revisions and events. Follow-up review rotates per axis and read-only parallel reviews inherit workflow concurrency. Isolation warnings stay in operator diagnostics. Timing tests measure silence against the recorded process exit.

The first shared-input test placed its manifest, input and scope under different owners. Correcting the fixture passed all 16 optional-reference cases.

The profile test pinned the previous normalized digest. It now checks the Skill switch, default concurrency provenance and the updated digest. Independent review added checks for zero-byte reads, preset matching by exact installed root and isolation warnings beyond the diagnostic display limit.

A three-family case verifies rotation when one backend is excluded. A concurrent check detected stale code maps during that change. Both maps were regenerated and checked again.

Local Linux source validation passed 1,162 cases. Governance and architecture passed 129, Autopilot 336, Task MCP 246, optional references 16, quota and timing 101, Skills, model switching and web interfaces 251, and experience and control flow 83. Another 63 selected preset and timeout cases exercised related paths. Both code maps, preset synchronization, Ruff, complexity, Pyright and local public-content scans passed. Live inference, production isolation, hosted CI and installation remain unverified.

## Plan A round 3 remediation

Every engineering review binds prior reviews and adjudications at admission, defaulting to two empty lists. Dispatch, settlement and follow-up reject missing or mismatched digests. When verification fails, human status warns the operator and shows readable findings from the original response without IDs.

The fenced SQLite transaction commits the decision and all ordered events together. Notifications follow commit. Replaying a committed decision checks the journal without appending events. A repair card requires a sealed cumulative inventory matching the baseline and final commit with at least one changed file. Empty commits and full reverts yield `no-change`. Missing or unverifiable inventories yield `incomplete-evidence`. Binary changes qualify without line changes.

Linux source results for this commit follow the pytest command order below. The seven-file group passed 462 cases, RSI and memory passed 367, Autopilot passed 90, handoff passed 14 with 137 deselected, and sandbox acceptance passed 18 with 35 deselected. The full rollback suite passed 28 cases with FastAPI and MCP. System Python passed 25 and skipped two HTTP tests without FastAPI and one native handoff test without MCP. All 60 quota and provenance cases passed.

Preset synchronization, both code maps, Ruff and complexity checks passed. Pyright reported zero errors and warnings. MkDocs built both locales in strict mode. The commands use the project test environment and the documentation environment's `mkdocs`. Tests used local Git, substitute providers and test sandbox policies. Live providers, the production sandbox, installation, hosted CI and four-axis review remain unverified.

```bash
PYTHONPATH=src python3 scripts/dev/sync_presets.py --check
python3 scripts/dev/gen_code_map.py --check
ruff check src/ tests/
ruff check --select C901,PLR0911,PLR0912,PLR0913,PLR0915 src/ergora/autopilot/{_acceptance,_completion,_decisions,_events,_provenance,_resolution_signals,_store,slice_metrics}.py
pyright src/ergora
PYTHONPATH=src python3 -m pytest -q -n 8 tests/test_repo_governance.py tests/test_architecture_boundaries.py tests/test_presets.py tests/test_review_packets.py tests/test_slice_metrics_and_recovery.py tests/test_experience_lake_and_lessons.py tests/test_shared_cases.py
PYTHONPATH=src python3 -m pytest -q -n 8 tests/test_rsi_policy.py tests/test_memory.py
PYTHONPATH=src python3 -m pytest -q -n 6 tests/test_autopilot.py -k 'adjudicat or review or distill or decision or automatic_swap or compaction_advisory or fenced_run_writes'
PYTHONPATH=src python3 -m pytest -q tests/test_autopilot_handoff.py -k 'engineering_review_ledger or adjudicat or rotat or swap or non_owner or decision_replay or owner_decision_journal or committed_revision'
PYTHONPATH=src python3 -m pytest -q tests/test_autopilot_storage_reliability.py -k 'acceptance or sandbox or landlock'
PYTHONPATH=src python3 -m pytest -q -n 6 tests/test_checkpoint_rollback.py
PYTHONPATH=src /usr/bin/python3 -m pytest -q -rs -n 6 tests/test_checkpoint_rollback.py
PYTHONPATH=src python3 -m pytest -q -n 4 tests/test_quota_pause_and_provenance.py
python3 - <<'PY'
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
with TemporaryDirectory(dir=".pytest_cache") as site:
    subprocess.run(["mkdocs", "build", "--strict", "--site-dir", site], check=True)
    for page in ("index.html", "zh-CN/index.html"):
        assert (Path(site) / page).is_file()
PY
```

**Sibling Sweep** compared first and follow-up reviews with and without owner receipts. Dispatch, automatic acceptance, manual approval and history reads share admission verification. The single decision writer preserves the order required by completion and observation. Acceptance reports, completion and repair cards share the producer check. Path lists supply review materials. No other repair gate relied on commit history. Transition and inspection share one advisory selector. Both current and archived measurements retire preflight warnings.

```bash
git grep -nE 'context_sha256|review_carry_sha256|read_admitted_leaf_bindings|bind_frozen_review_requirements|verified_review_history|interpret_leaf\(' -- src/ergora/{autopilot,interfaces}
git grep -nE 'planned_events|publish_decision_events|_commit_pending_decision|decision_events\(|decision_recorded|change_metrics|diff_paths|commits_since_baseline|producer_acceptance_passed|preflight_compaction_advisory|status_advisory\(' -- src/ergora/autopilot
```

## Plan A pre-R2 hardening

A repair card requires a passing host command on the candidate and an independent required approval. Workflow completion still permits omission of the command. [Lesson qualification and reason codes](../improvement/retrospectives.md#local-lessons-at-run-boundaries) cover the original proof, correction and recall rules. The observer distinguishes missing metering from incomplete evidence. SQLite decides insertion, duplication, expiry and fencing under the same transaction.

A repeated unresolved finding supersedes its origin. The brief retains the successor ID and only includes evidence for findings shown in full. Reviewers and operators act on the latest blocker. Same-line findings share a single line heading. [Follow-up procedure](../review/invoke-and-aggregate.md#recheck-earlier-objections)

**Sibling Sweep** compared failure signatures, measured wins, repair cards and both sources of falsified constraints. Both workspace paths now check capture completeness and full responses. Workspace contradictions retain the reviewer digest. Local and shared recall reject missing proofs and corrections preserve the original binding. Failure and benchmark rules are unchanged. Ledger replay, assignments, briefs, admission, approval, settlement and status use the same finding history. An unresolved successor cannot demote a blocker to P2.

Local Linux source checks passed 937 cases across the five selections below (462, 364, 87, 6 and 18). Preset synchronization and both code maps matched. Ruff passed, Pyright reported zero errors and warnings, and both locales built in strict mode.

```bash
PYTHONPATH=src python3 -m pytest -q tests/test_repo_governance.py tests/test_architecture_boundaries.py tests/test_presets.py tests/test_review_packets.py tests/test_slice_metrics_and_recovery.py tests/test_experience_lake_and_lessons.py tests/test_shared_cases.py
PYTHONPATH=src python3 -m pytest -q tests/test_rsi_policy.py tests/test_memory.py
PYTHONPATH=src python3 -m pytest -q tests/test_autopilot.py -k 'adjudicat or review or distill or automatic_swap or compaction_advisory'
PYTHONPATH=src python3 -m pytest -q tests/test_autopilot_handoff.py -k 'engineering_review_ledger or adjudicat or rotat or swap'
PYTHONPATH=src python3 -m pytest -q tests/test_autopilot_storage_reliability.py -k 'acceptance or sandbox or landlock'
```

The first rejection fixture triggered an unintended second writer round. Limiting it to one round isolates the human decision. A parallel timeout test observed a cleanup failure. The serial storage selection passed with the same deadline and assertions. This Linux host reported Landlock ABI 1. Production admission refused it. Positive pipeline tests used the public probe and policy hooks. Production ABI 4 or later, external providers, installation and hosted CI remain unqualified.

```bash
git grep -nE 'failure_signature|verified_resolution|verified_win|falsified_constraints|lesson_from_markdown|capture_complete\(|response_eligible\(' -- src/ergora/improvement/{lessons,memory,shared_cases}.py src/ergora/autopilot/{_incident_projection,_resolution_signals,observer_input}.py
git grep -nE 'CLEARED_STATES|\blatest\(|_brief_findings\(|ledger\.(append|assigned|blocker_owners|brief|display_sources|settled|validate_[a-z_]+)\(' -- src/ergora/development/review src/ergora/autopilot src/ergora/interfaces
```

## Audited finding decisions and large reviews

Plan A slice A2A lets an operator dismiss a P0/P1 or accept its risk at final approval. The decision journal binds the canonical list by digest. Follow-up admission verifies the original receipts and journal, then checks reviewer ownership for the remaining blockers. The source report retains the original verdicts. [Operator procedure](../review/invoke-and-aggregate.md#recheck-earlier-objections)

The reviewer brief summarizes cleared findings and older P2s. It retains evidence from reviews with uncleared findings or fresh observations. Workspace admission measures the committed range from the review base to the starting HEAD. Runtime warnings take precedence. [Large review commands](../review/materials.md#plan-a-large-review)

The first round cannot carry decisions. Later rounds can carry decisions only for earlier findings. Admission and human status verify the original results, tasks and journal together. Status warns and hides IDs on failure. Approval rejects adjudications if the pending ledger differs from the rebuilt ledger. Disputes show the original location, summary and attempt. Observers use the same decision digest as the publisher. Runtime measurements retire the preflight warning even after a successful compaction.

## Follow-up reviews and workspace lessons

Follow-up review compares each declared model family with the last verified effective family before selecting routes. Explicit routes and an explicit opt-out survive profile export. Autopilot checks the new candidate against the prior ledger after freezing the review packet.

Workspace resolution uses the frozen graph, sealed workspace capture and original review result. Benchmark and diagnostic evidence retain priority. A trial must advance the incumbent with complete evidence. A benchmark seed alone cannot produce a repair card.

Lesson scope uses the linked worktree’s starting commit. Stagnation and repair lessons share the capture completeness check. Distillation checks structured responses up to the Agent result limit. Incomplete writer or reviewer evidence prevents a card. An excluded diagnosis can fall back to an eligible writer summary.

## Incident and research checks

Incident packets retain run counters and event references. A proposal requires a fresh projection of the receipts on disk. Altering a receipt after reservation blocked the proposal even with unchanged SQLite counters.

Research admission now selects each route once and passes it to the download worker. Redirects receive a new check. Saving explicit policy defaults preserves the request digest. Public search probes use the validated address even when a proxy bypass takes effect. The console retains observation history for query-only tools. Tracker snapshots check proxy settings, and role changes redact stored proxy credentials without changing configuration digests.

The first redaction test tried to display a proxy object that the constructor already rejects. Separate checks now cover the rejection message and the representation of a valid proxy. The probe fixture retained its required implementer binding after an initial configuration failure.

Local source checks passed 586 cases in 13 suites, 22 selected replay and packaging cases, and 19 additional readiness and routing cases. Both code maps, preset synchronization, Ruff, complexity checks and targeted Pyright passed. Pyright used the optional Temporal package. The repository hygiene scan passed. External confidentiality rules and live providers were outside this run.

## Live reads and event replay

Read-only queries now wait 10, 25 and 50 ms for a missing WAL index before raising `WalWithoutShmError`. Project lookup and blob verification leave the original index absent. Local recall checks the database and WAL again after reading a private copy. A concurrent write forced two reads of the same exposure and the metrics counted it once.

Run listing reads the ordered IDs first, loads one projection at a time and skips runs deleted meanwhile. Replay rejects an empty page before the pinned sequence. The benchmark reviewer accepted the inline patch with exactly three upstream reserves and switched to paging with one byte less.

The first governance run flagged two obsolete module exemptions. Removing them lowered the complexity exemption count from 63 to 61. The selected Linux source checks passed 735 cases across 12 files, including the two filtered selections. Both code maps, preset synchronization, Ruff, extended complexity checks and targeted Pyright passed. These checks cover local source only.

Live SQLite queries retry once through a read-only connection when a writer invalidates the immutable read. Strict inspection rejects a populated WAL without its index. Local recall rebuilds the missing index on a private copy. Tests covered schema and query errors with changed and unchanged database stamps. On a filesystem with coarse timestamps, a writer that closes and checkpoints within one tick can leave the same stamp. The concurrent test keeps the committed WAL visible until the read completes.

Opening acceptance reads one event. Replay read 513 events in pages of up to 256 and excluded an append after the first page. Nested workflows preserve entry prerequisites without exporting them as additional evidence. Benchmark prompt estimates now include indirect Job and planner inputs. The retry pilot reproduced the dropped diagnostic, retained the original attempt within 150 bytes and rejected both an oversized candidate and a missing attempt ID.

With Git execution blocked, the six incident, control and artifact suites passed 156 cases with six skips. The seven memory, state, architecture, governance, preset and graph suites passed 483 with 169 skips. The profile test passed and eight Autopilot cases skipped. Separate checks with projects registered directly in SQLite passed all 259 memory cases and all eight upstream failure cases. These counts overlap the source runs. Both code maps, preset synchronization against the local tree, public hygiene, Ruff, changed-function complexity and targeted Pyright passed. The integration owner still needs Git-dependent checks and external confidentiality rules.

## Troubleshooting controls

Replaying an older multi-leaf graph preserves its admitted classification. Benchmark planners and reviewers receive the original Job measurement through indirect dependencies. Reviewers also receive the planner’s selection. A local driver produced scores of 119 and 201 with a substitute model command. The reviewer tasks included both original result digests and rejected a stale or altered Job receipt.

A diagnostic producer now checks its verified response before cancelling unsent siblings. An explicit null revision route retained the original attempt through manual acceptance after reopening. Staging stopped below the wall floor without booking the leaf and dispatched it once after extension. The factual reviewer verified its compact retry at the exact byte limit. Eight spare bytes prevented a second booking.

Closed SQLite reads leave sidecars unchanged. Active recovery can finish interrupted publication of block tables and workspace receipts. Read-only capture inspection rejects incomplete publication. The CLI and HTTP routes apply the same preset role restrictions.

The nine selected source suites passed 449 tests with 111 skips. The focused Autopilot run passed two tests, including the unchanged profile digest, and skipped four. A local guard blocked Git and used the pre-edit preset tree for synchronization. Both code maps, preset pins, public hygiene, Ruff and Pyright passed. Extended complexity checks found no violations in changed functions. External confidentiality rules were unavailable. The integration owner still needs Git-dependent checks.

Additional artifact, migration and workspace view checks passed 82 tests with one skip. The related package, backup, query and routing suites passed 81 with 41 skips and one failure. Renaming an open empty directory on NFS produced a stale file handle during inventory. The same test failed with the original storage implementation.

The troubleshooting preset can stop on an evidence-backed diagnosis without launching the writer or granting acceptance. Its reviewer requires 600 seconds of remaining wall time when the total grant exceeds that floor. Conditional revisions use the original Agent result and preserve unaffected attempts. The startup event and TUI report the effective concurrency limit. Project role inspection and binding accept a bundled preset filter.

The initial source checks exposed an import cycle, a missing configuration fallback during manifest replay and an ambiguous scheduler return path. The corrected dependency and type checks passed. A local provider substitute exercised native receipt storage, digest checks and recovery. Four mandatory attachments reconstructed the 261,120-byte JSON input. The audit rejected incomplete coverage.

The six selected suites passed 380 cases, including 23 new regressions. A local guard prevented Git execution and skipped 103 cases. Separate probes confirmed a pause during staging with zero bookings and a default-route revision with cold owner receipt verification. Both code maps, preset synchronization against a pre-edit snapshot, Ruff and Pyright passed. Extended complexity checks found 19 existing diagnostics outside changed functions. Public hygiene passed. External confidentiality patterns, Git-dependent cases and live providers remain unverified.

## Experiment evidence

Use `ergora exp list` to locate a run, `show` to inspect a snapshot, `read` with a returned reference to page through evidence, and `diff` to compare attempts and settlements. The reader rechecks run and event identities after inspection. Incomplete evidence cannot authorize execution. Closed databases stay free of new WAL sidecars. An existing live WAL requires its shared index.

`ergora exp diff RUN RUN --round-a 1 --round-b 2 --json` inspects one snapshot and selects each round before reducing retries. The two sides retain original attempts, sequences, timestamps and digests. The `changed` list compares outputs by round, node and dispatch order within that node. It ignores run-local IDs and elapsed time. Check `attempt_outputs` for verdicts and result digests and `failure_diff` for added and removed failures. Each invocation reopens the evidence.

`ergora exp show RUN --json` reports Task MCP coverage per verified attempt. Use the run's `mcp_coverage` reference with `ergora exp read RUN --ref REF --offset 0 --length 16384 --json`. Follow `next_offset` or add `--grep PATTERN` to filter a page. The report covers successfully read resources and explicit ingestion targets. List, outline, grep and query calls earn no read bytes. The audit capacity flag marks a limited trace.

Byte ranges are half-open. With native output digests, only matched reads count toward `spans` and `missing_bytes`. An unmatched transcript gives zero matched bytes. With server evidence alone, matched bytes are null and the spans reflect server replies. Repeated bytes count overlapping server reads. The final unread range can combine multiple gaps after the first 15. Missing-byte totals remain exact. Coverage is observational and leaves feedback identities and acceptance rules unchanged.

`ergora exp failures --workflow ID` filters the recent window by workflow. A cluster belongs to one project, workflow version and root digest. Missing workflow metadata appears as `workflow_unattributed`. The `version_rollups` field groups related clusters by family without combining their admission counts. After verifying exposure to the selected artifact, `exp assess` follows the target family across upgrades. An older decision without a recorded family cannot establish that comparison.

`ergora exp inspect` verifies receipts and optionally publishes a sealed packet for [incident decisions](#incident-decisions). To silence a hint, use `ergora exp dismiss --project PROJECT --cluster KEY --run WITNESS` with a listed `witness_run_id`. Omitting `--run` searches the latest 1,000 project runs and active feedback. Dismissal records the evidence and affects hints for that cluster and Ergora version only.

Diagnostic workspace lessons require a structured hypothesis and contradiction under `falsified_constraints`. The required independent reviewer must confirm the producer’s observation and identify the captured artifact by digest, or supply the original verified trial constraint. The captured end commit scopes the lesson. Cross-commit recall requires matching environment facts and an independent target witness matching the stored witness. A correction cannot extend recall beyond 30 days from the recorded terminal time.

Source checks exercised missing sidecars, early failures, dismissal, snapshot drift, evidence integrity and blind recall isolation. A local synthetic replay of 13,800 events across 30 runs took 12 ms for one hint, 274 ms for clustering and 395 ms for inspection. These measurements exclude live receipt verification and provider calls. Git-dependent checks and production measurements remain open.

An empty WAL left by an earlier reader caused an intermittent missed hint. The reader now checks that the database and empty WAL stayed unchanged and uses the live index for populated WALs. The six selected source suites passed 173 cases, including 29 focused checks. The local runner blocked Git before execution, skipping 135 cases. That run recorded the tight-budget retry as an expected failure. Migration, memory, shared case and policy checks passed 302 cases with 75 skips. All 11 command completion tests passed. Both code maps, public hygiene, Ruff and targeted Pyright passed. Extended Ruff found no new complexity violations. External confidentiality patterns were unavailable.

## Prospective audits and controls

Passive `exp assess` can flag a reported quality escape. Without independent inspections the failure rate is unknown, including when the count is zero. To measure it, register an evaluation before running the test workloads or learning audit labels. A plan can contain scheduled slots, a production window or both. Replace the example digests and dates, and set `cohort` to the returned `cohort_digest`.

```json
{
  "subject_kind": "agent",
  "subject_digest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "leaf": "root/audit",
  "slots": [
    {"slot_id": "control", "kind": "clean_twin", "workload_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}
  ],
  "production": {
    "window": {"start": "2026-12-01T00:00:00Z", "end": "2026-12-08T00:00:00Z"},
    "sampling_policy": {"sample_size": 20},
    "seed": "audit-01"
  }
}
```

```sh
ergora exp eval schedule --project demo --plan plan.json --json
ergora exp eval observe --project demo --cohort "$cohort" --slot control --observation observation.json --json
ergora exp eval adjudicate --project demo --cohort "$cohort" --slot control --human --adjudication judgement.json --evidence-file replay.log --json
ergora exp eval summary --project demo --cohort "$cohort" --json
```

- Choose `workflow`, `agent` or `skill` for `subject_kind`. Current receipts cannot prove file execution. Use `leaf` to select one reviewer. Without it, each workflow follows the host’s required-review policy. A nested workflow needs a required reviewer within its own dispatched leaves. An Agent or Skill needs a verdict from a reviewer that used it. Specify the leaf if those verdicts conflict. An optional `optimization_id` must match the exact candidate. Assessments return separate cohort summaries under `prospective_ledger`.
- Each slot has a unique ID, a kind (`fault`, `clean_twin` or `manufacture`) and a `workload_sha256`. Freeze a preview with `run start --no-advance` and pass its full JSON (omit `--compact`) to `ergora.improvement.eval_ledger.workload_sha256(run)`. This hashes the normalized inputs and frozen initial context, including the actual task, packet, evidence and repository revision. It also binds any benchmark, frozen measurement contract and admitted acceptance command. Register the digest, then start a fresh run with those materials. The preview itself predates registration.
- Use `manufacture_parent_slot_id` for dependencies. A failed parent blocks its entire branch, preserving every slot.
- Production sampling uses verified approvals of the subject from completed runs or runs awaiting acceptance, by host update time in the half-open window. Register before feedback or adjudications. Use `{"by_workflow":{"review":10,"audit":5}}` in place of the sample size to draw separately in each eligible workflow. Each draw is capped by the population. The host freezes all eligible IDs, ranks each run by the canonical hash of the population digest, seed and run ID, and records the inclusion probability. These slots already have an observed approval.
- For a new run use `{"status":"completed","run_id":"RUN_ID","violations":[]}`. The original receipts supply the decision. For `manufacture_failed`, `runtime_failed`, `budget_exhausted` or `integrity_violation`, omit the run ID and supply `--evidence-file` or a stored `evidence_blob`.
- A human judgement can be `{"ground_truth":"clean","defect_caught":false,"fabricated_allegations":false,"reason":"Independent replay passed"}`. The other labels are `faulty` and `unresolved`. Only an explicit human correction can supersede the latest `seq`, by adding `supersedes_seq`. Earlier evidence stays verifiable.
- For an independent oracle omit `--human` and the evidence file. Supply `{"source":"oracle_run","oracle_run_id":"RUN_ID","attempt":"ATTEMPT_ID"}`. Its original `artifacts.response` must provide the three labels and a `case` object with `project`, `cohort_digest`, `slot_id` and the summary's `case_sha256`. For `source: template_forge_eval`, replace `attempt` with `archive_sha256`. The host reopens the comparison binding and matches case ID and input digest before grading the original reviewer's `defects`. Keep the oracle run and its comparison seal available for replay. The oracle must be a distinct, later run that never executed the evaluated subject.

The read-only summary reports faulty approvals and catches (D1), audited approval escapes (D2), valid clean false blocks and non-passes (D3), and completion without violations across all scheduled slots (D4). Read D2's resolved rate alongside unresolved audits, Manski bounds, inverse-probability weighted bounds and the Hájek ratio. Only explicitly registered `"design":"independent_binomial"` observations with a supported unweighted design receive 95% Clopper-Pearson and Wilson intervals. Continue a truncated slot list with `--after-slot` and `next_after_slot`. Each page includes the full counts for its workflow strata. Overall rates and denominators cover the entire cohort.

## Incident replay and progress

Observer candidates retain the original project Skill bindings. Capture inspection leaves interrupted publication and acceptance journals intact. Only active dispatch recovery may resume an unpublished capture. Forward event readers start at the oldest event and pass the returned snapshot sequence to later pages. The lower and upper cursors are exclusive. The snapshot sequence itself is inclusive.

Leaf heartbeats summarize native notifications and cumulative tool counts. The default idle cadence is one event every three intervals after the first heartbeat. Antigravity counts successful indexed Task MCP list completions separately from reads. These observations provide diagnostics only. Delivery still requires the original receipts.

Six local replays passed without a GPU. A strict expected failure reproduces identical reviewer input digests after a retry with eight prompt bytes to spare. The later pilot below checks the correction. The source checks covered synthetic streams and local storage. Live providers and deployment remain unverified.

The eight selected suites passed 192 cases. The local check blocked Git calls before execution and skipped 333 cases. A separate set of 16 progress and adapter checks passed. Both source maps, standard Ruff and targeted Pyright passed. Extended complexity checking still reports four existing findings in the invocation module, which remains on the repository exemption list. Integration needs the Git-dependent tests and a decision on the existing complexity debt.

## Incident decisions

Run `ergora exp triage --packet incident/incident-packet.json` to recheck the sealed packet and reserve an admitted incident. The host records the read-only Task MCP contract and the observer limit in the existing v2 optimization table. Use the bundled `ergora-rsi-triage` Skill to inspect raw event slices. Supply its response through `--policy` as a JSON object with a `decision` field. Keep the same budget settings on both calls. Optional `campaign_budget` contains `tokens` and `wall_seconds`. The share cannot exceed 5%. Triage validates the budget and decision before reserving. Repeating a normalized decision returns the same record. A different proposal or reason for the same incident and policy fails. The command does not invoke a provider or launch a builder.

A decision contains `decision_kind` and either a `reason` for `NoChange` or one `proposal` for `RsiProposal`. Use the Skill's fields and a scope keyed by project, workflow or node. A rejected or reverted hypothesis requires a causal discriminator with a stored evidence digest. Check `ergora exp decisions` for the revision and staged builder arguments. Ambiguous interruptions require reconciliation.

Use `ergora exp history --id "$id" --limit 50 --json` to trace committed revisions, including intermediate states saved together. Pass `next_after_revision` as `--after-revision` to continue. Use `--revision N --full` for the stored decision at one revision. For existing v2 decisions, history starts at the next change. Reconciliation holds a cleanup lock through commit and leaves SQLite available during scratch removal. If interrupted, retry with the same revision while it is still current.

Use `ergora exp verify --id "$id" --expected-revision "$revision" --verifier check.py --before incumbent.py --after candidate.py --delta-cost 0 --reported-cost-complete --out receipt.json` to save a signed receipt. This example assumes complete accounting and zero incremental cost. The verifier receives a frozen file path followed by `replay` or `control`. It must exit 1 without diagnostics for the reproduced failure and 0 for both candidate checks. The host pins the artifacts and signed receipt in the local store. Python isolated mode and process cleanup do not provide an OS sandbox. Protect the state directory and keep verifier ownership separate from candidate authorship.

Verification emits signed JSON including the verdict. To recover a pending receipt, get the current revision from `ergora exp decisions` and run `ergora exp receipt --id "$id" --expected-revision "$revision" --out receipt.json`. A different existing file is never replaced.

Use `ergora exp adopt --verification receipt.json` with the record ID, selected digest and expected revision. Add `--strict` to exit 1 after recording a rejected or inconclusive verdict. Approval requires `--approve`. Positive cost also requires explicit authorization and an incremental cost and avoided failure ledger. Selection and rollback update local custody only. Host changes require a runtime witness. Use `ergora exp assess` to check exposure. A recurrence advises demotion. Use `ergora exp revert` with a reason and expected revision to restore the prior selection.

After an interruption, get the current revision from `ergora exp decisions`. On Linux, reconciliation detects an exited local verifier directly, removes its private scratch directory and refuses to interrupt a live verifier. Remote recovery relies on lease expiry. Use `ergora exp reconcile --id "$id" --expected-revision "$revision" --resolution retry` to reserve it again or choose `abort` to reject it. Both reopening and approval verify all discriminator bytes. Assessment and rollback require the current selection's record ID even when a later selection reuses a digest.

Repository search skips files with NUL in the first 64 KiB, including on resume. Symbol reads accept absolute lines or a byte offset within the declaration. Continue while `truncated` is true. The recovery checks killed a live Linux verifier and exercised both resolutions. The Linux CI group now includes the custody suite.

The inspection, triage and dismissal hints retain the selected state directory. Inspection and triage share an output directory derived from the cluster, project, runs and milestone. Task MCP indexes Python declarations without emitting escape warnings from the target source. Its launcher, artifact queries, the local benchmark wrapper, both workspace helpers, the isolation probe and the Linux subreaper now disable bytecode writes explicitly in isolated mode.

Triage checks the complete decision and stores the incident packet in one transaction. The 60 KiB proposal limit excludes the recovery resolution and counts the revision as one digit, so retries keep the same allowance. The full record remains limited to 64 KiB. Rollback reasons may use up to 2,048 UTF-8 bytes after JSON escaping. Verification rejects malformed cost ledgers before replay so the same revision remains available for retry. After artifact preparation, the write transaction starts the lease as it records the verifying state. On Linux, a live local verifier retains ownership past lease expiry when its start time and boot ID match. Both normal cleanup and recovery remove read-only child directories. `exp` writes both JSON and YAML in UTF-8 and retries short writes. Strict adoption preserves the failure exit code if the stdout pipe closes.

The current Linux source run covered 12 test files with 948 passed and 4 Windows-only process tests skipped. Task MCP passed 253 cases, custody and triage 37, verification and recovery 37, experiment evidence and lessons 35, and governance and architecture 120. The remaining 6 files passed 466 cases covering artifact queries, backend execution, Job runners, processes, workspaces and unified graph loops.

### Earlier pilots and validation

The offline pilot used synthetic failure receipts and a supplied triage decision. The original reviewer retry repeated its input digest. After the fix, a 140-byte allowance retained a verified attempt prefix and eight bytes failed closed. Separate child replays of the saved original module, corrected module and clean control exited 1, 0 and 0. The local decision progressed from insufficient exposure through one clean run to recurrence in one of two eligible runs, then rollback. No live provider, production adoption or deployment was exercised.

A second isolated run used the saved original file as the incumbent in the same custody flow. The signed receipt matched the stored bytes and reversal restored its digest. The three focused suites passed 58 tests, including all seven incident replays with no expected failures. The six architecture, governance, preset, Skill, memory and component suites passed 422 tests and skipped 191 under the local Git prohibition. Preset checks used a copy of the pre-change tree. Both code maps, public hygiene, Ruff and targeted Pyright passed. External confidentiality rules were unavailable. The integration owner still needs the Git-dependent checks and representative live evidence.

The follow-up used native receipts from a local provider substitute through inspection, triage, verification, adoption and assessment. Changing the original timing evidence removed the verified completion and prevented incident admission. The retry test reconstructed the prior capacity fallback from the current module. Local lesson corrections and shared publication both enforce the original terminal time.

Eight source suites passed 423 cases and skipped 188 before Git launch. The shared case suite passed 14 and skipped two. A separate check with pre-registered SQLite projects passed 22 memory cases, excluded from the original suite totals. Both code maps, public hygiene, standard Ruff, changed-function complexity and targeted Pyright passed. External confidentiality rules were unavailable. Integration still needs Git-dependent checks and live provider evidence.

## Workflow role bindings

Trial and benchmark workflows can bind roles at the root. Compilation checks capabilities, dependency order and independent review. Admission freezes the bindings and checks blind projections. Replay accepts earlier manifests without declarations. Only the bound planner receives the trial ledger. Other readers before the writer can use the verified incumbent. Readers after the writer use recorded producer evidence. Explicit Agent stages control handoff grouping without changing the source receipts.

All seven presets passed installation, compilation and a comparison of admission against the semantic summary. Only the engineering review bundle changed digest. Its architecture and correctness Skills now flag hardcoded graph assumptions. Correctness review also covers side effects in read-only operations. Preset synchronization used the original source tree as its baseline. A separate check rejected 26 invalid Skill changes.

On NFS, the native no-replace operation returned EINVAL for files and directories. Publication succeeded for both new targets and preserved both existing targets. The fallback links files exclusively. Directory publication checks for an existing entry before renaming. Concurrent publishers must serialize this operation because another process could create an empty directory between the check and rename.

The ten selected suites collected 929 cases. The first pass found a pinned version mismatch, an incomplete preverification fixture and an adjacent-pair lint violation. After correction, all 469 Git-independent cases passed, including 120 architecture and governance checks. Ruff, Pyright and the bilingual code map check passed. The remaining 435 Git fixture cases and 25 Git archive checks still need an environment that permits those commands. External confidentiality patterns were unavailable.

## Resource and recovery tests

The generated path checks first failed on mixed-case code suffixes under `docs/` and `.github/`. Review plans and Autopilot now count those files as source after checking generated files and tests. Pure renames retain their own category.

The suite shares Git commits, Autopilot workflows and a console DOM. Separate tests cover these failure paths.

- Task MCP compares pages with original bytes and independently measures the JSON response. Tests retain inventory corruption, checkout isolation, proxy races, budget limits, native delivery and historical receipt replay.
- Projection and workspace tests keep blind inputs separate from author feedback. They check subject identity, sidecar agreement, Unicode names, ordered handoff recovery, interrupted publication and stale reservations.
- Process, graph and storage tests retain startup cancellation, descendant cleanup, crash and memory failure evidence, retry ownership, detached jobs and original event ordering. Console tests still drive escaping, stale responses and confirmation through the UI modules.

The tests dropped a fabricated terminal snapshot missing a field that the snapshot builder always supplies. The no-admission case still uses the real builder. Failed prompt admission now checks for leftover run directories. Initial checks caught an incorrect assumption about parent directory cleanup and optional values in the new fixtures.

Four deterministic Hypothesis properties cover byte paging, single-byte gaps, change classification and blind briefs. A state machine starts a real run, counts provider submissions and compares each transition with SQLite records. STOP guards dispatch, completion and new decisions in the same transaction. The checks also cover stale writers, event sequences, operation identity, handle recovery, database integrity and foreign keys.

Independent review caught two expectations that relied on the writer. Tests now construct interrupted publication journals and compute request digests independently. In temporary copies, changing the JSON byte count and ignoring coverage gaps each caused a test failure. The architecture check also rejected a 251-line test, a duplicate Git initializer and a production size oracle.

Under the architecture counting rule, test Python fell from 86,325 to 83,515 lines. The 23 tests over 250 lines were split. The longest function starting with `test_` now spans 248 lines, down from 1,028. The four properties ran 50 generated examples each and the state machine ran 20 sequences with a 15-step limit. Without Hypothesis, only the optional module skipped in a separate collection check.

Linux source verification covered all 4,626 cases once in 425.72 seconds across parallel groups. It passed 4,606 and skipped 20 requiring another platform or optional tools. Isolated subprocesses used a private copy of the environment pointing to the same source. All 125 property, architecture and governance checks passed, as did preset synchronization, both source maps, Ruff and Pyright. Native Windows and live providers remain unverified.

## Agent execution and process ownership

Only the standalone peer and its own tests used the outbound client. Removing both leaves configured backends unchanged. The terminal, web console and doctor now use local brand and keybinding data without loading character packs. The plain banner remains available.

The committed-round wait adapter had no production caller. Its fixture and dedicated service check were removed. The terminal checkpoint test still rejects entry into a wait. The separate `workflow plumbing graph receipts --online` command authenticates original history and still needs the optional SDK. Local execution and offline receipts require no service.

The four Linux source suites for UI, backend gates, graph receipts and unified loops passed 335 cases. The removals reduced Python source by 3,204 production lines and 1,008 test lines under the architecture counting rule.

The execution code now separates admission, dispatch, settlement and inspection. [Source ownership](../architecture/module-map.md#agent-calls-and-owned-processes) lists the graph, native session, Task MCP and process owners. Git configuration probes and object reads share descendant cleanup and bounded diagnostics. Inventory admission checks each distinct blob once. Continuous coverage, content verification and original attempt bindings still apply. The GPU guard binds all Linux supervision sources used during execution.

Initial checks found stale test imports, a removed console hook, an unnecessary session argument and incomplete runtime dependency declarations. They also caught two typing errors in the new checks and CLI dispatch. Independent review identified an obsolete CLI pin in the notices and a terminal command that silently ignored unsupported arguments. Both were corrected. Further source tracing removed 71 lines of unused recipient preparation, update lookup and process checks. Original receipts retain their validation paths.

Under the architecture counting rule, production Python fell from 88,534 to 85,128 lines and tests from 87,237 to 86,325. The largest new module has 557 lines. The size exception list fell from 33 to 24 with no cap increases. Function-specific limits replaced four file-wide complexity exemptions.

Linux source verification passed 4,307 tests. The 20 skips require another platform or optional tools. The grouped results cover all 4,327 collected cases once. All 119 architecture and governance checks passed, along with preset synchronization, both source maps, Ruff and Pyright. A private environment copy kept isolated subprocesses on the selected source. A separate core-only wheel smoke check exercised doctor, missing SDK diagnostics and a supervised command. A strict offline site build with a cached Mermaid bundle produced 82 matching page pairs. Live providers, a live history service, physical GPUs and native Windows remain unverified.

## Dispatch and workspace evidence

Autopilot now separates input preparation, dispatch, settlement and handoff verification. A new dispatch batch reads its frozen timeout record once. A recovered reservation still has to match the original attempt, grant and deadline. [Source ownership](../architecture/module-map.md#autopilot-dispatch-and-evidence)

Git configuration probes, material reads, workspace observations and rollback use one bounded runner. The workspace report exposes reviewer facts, including committed change metrics. The host reads a single structured receipt and checks its binding while streaming the report. The acceptance journal retains enough information to finish an interrupted publication without reading a receipt out of Markdown.

Handoff readers load owner history and run state at one SQLite epoch. The admitted owner context and native task digest bind ordinary inputs. Reviewers still need independent checks for projected content, operator evidence, upstream identity and continuous read obligations. A report missing the current receipt binding or an owner run missing the context binding fails verification. Existing evidence keeps its original identity.

The first full source run exposed stale test patches and missing reviewer metrics. Independent review also found an empty Git tree failure and a second interruption during acceptance recovery. Both failures reproduced locally. The corrected tests verify an empty materialization and recovery of the same failed acceptance after publishing only the report. Artifact generation checks still detect changes between unlocked preverification and settlement.

The second run exposed three changes in rejection diagnostics. Eligibility checks again reject a missing approval before reading the result, and lost owner metadata exposes the original manifest mismatch. All 11 focused rechecks passed.

The final Linux source suite passed 4,357 tests and skipped 21 native-platform or optional-tool cases. A Landlock fixture emitted one warning about forking in a multithreaded process. A private environment copy selected the current source for isolated Python. All 112 architecture and governance checks, both code maps, preset synchronization, Ruff and Pyright passed. The module ratchet fell from 39 exceptions to 33. The largest new module has 571 source lines. Live providers and native Windows remain unverified.

## Concurrent recovery

A short-lived submitter now publishes the Linux worker identity and operation key before handing off a command. Threaded Jobs publish their key before starting. When an owner-backed attempt was never sent or the operator confirms it absent, the attempt fails with its original reservation intact.

The SQLite writer checks STOP before accepting a decision. Competing notes, STOP and settlement reload stale run state for up to three attempts. During live settlement, leaf and checkpoint events commit with their state. Backup verification resolves private staging paths so a symlinked temporary directory works with file-backed blobs.

The original failures reproduced locally. A competing note also exposed duplicate checkpoint events during retry. A workspace interruption test still targeted the old event writer. Its three cases now inspect both the leaf and event across interruptions before insertion, after insertion and after commit. All three passed.

Across 15 Linux source suites, 1,085 tests passed and two were skipped. Independent review identified a brief incorrect running status for queued GPU Jobs. A fresh observer now uses the GPU marker in the operation receipt to preserve the pending state. The final eight suites passed 686 tests, including architecture and governance checks. A Windows junction and the Temporal CLI were unavailable. Preset synchronization, both code maps, Ruff, Pyright and local hygiene scans passed. GPU checks used simulated inventory.

## Shared graph coordination

Standalone execution and Autopilot now use the same graph plan for dependency checks, concurrency limits, completion and selective recovery. Autopilot applies the same failure and checkpoint order after a live dispatch or a recovered attempt. A retry retains verified completed siblings. An unresolved external operation still requires reconciliation.

An installed custom workflow with renamed leaves exercised four rounds, including advancement, interruption during rollback, restart, ledger replay, review read coverage and handoff. A local Job benchmark also exercised renamed leaves and a renamed request port. The initial governance check found excessive complexity in recovery. Live and recovered attempts now share the elapsed-time calculation.

The first full run exposed three projection checks that assumed a feedback path before admission and an isolated CLI loading a different installation. The projection check now uses the benchmark reviewer role. The rerun used a private environment copy with the source under test on its isolated import path. Independent review also identified an early timeout check against a provisional wall limit. The regression test covers both explicit and graph-derived limits.

Linux source verification passed 4,347 tests with 21 skips. Preset synchronization, both code maps, Ruff, Pyright, architecture and governance checks passed. A comparison against the previous coordinator matched 5,306 scheduling steps across 500 generated graphs. These checks used local Jobs and simulated model responses. Live providers and workload performance require separate evidence.

## Detached Jobs

Autopilot can hand an authorized local or Kubernetes Job to a separate execution owner and recover by its original key and handle. An ambiguous submission requires explicit resolution. The decision and audit event commit together. [Operator guide](../operations/autopilot.md#detached-jobs-and-recovery)

Review commands now accept abbreviated commit IDs, a planning output directory alias and a packet file path. A missing requirements file fails early. Antigravity timing counts successful Task MCP reads and includes provider usage from the same bounded transcript.

The first full run found a different installation on the isolated CLI path, a missing node field in benchmark replay and complexity violations. All 84 focused rechecks passed after corrections. Detached execution checks cover four interruption points, lost acknowledgements, manual attachment, STOP, timeouts and release with simulated GPU inventory. Interrupted writer checks verify direct capture of surviving commits and evidence.

Independent review found gaps in cancellation after lost replies, GPU ownership after driver loss, oversized request replay and elapsed time accounting. The corrected owner retains the driver lock through submission. A Linux test killed the driver during preparation and verified that recovery waited for the original owner. Three separate CLI invocations observed one local Job through final review. A simulated Kubernetes API recovered a lost acknowledgement by label and returned the original logs.

The final Linux source run passed 4,341 tests with 21 skips and one warning about forking in a multithreaded process. A temporary import path selected the current source for isolated Python. After adjusting a long test argument for portability, all 101 focused checks passed. Preset synchronization, both code maps, Ruff, Pyright and public hygiene checks passed. Native Windows, live Kubernetes, physical GPU and real model execution remain unverified.

## Durable run records

Run admission, bindings and opening events commit together in SQLite. Updates compare the run epoch. A prepared dispatch retains its input, attempt and deadline. The console and handoff checks use the same records, with events paged by sequence. Offline verification covers committed WAL data and content-addressed files. At that checkpoint the external operations table reserved storage only.

Initial checks exposed obsolete fixtures, an unstable test identifier during parallel collection and an isolated CLI loading a different installation. Independent review found races during rollback and STOP, a gap between automatic acceptance and event publication, a missing console byte limit and reader commands that could initialize a database. Rechecks passed after correction. Competing workspace actions now serialize through the rollback commit. Leaf execution releases that guard. A committed STOP blocks dispatch and acceptance.

The final Linux source run with twelve pytest workers passed 4,311 tests and skipped 21 platform or optional-tool cases. The cancellation fixture now publishes both process IDs atomically after an earlier read saw an empty file. One process cleanup test reported a warning about forking with multiple threads. Preset synchronization, both code maps, Ruff, Pyright and architecture checks passed. A local provider substitute completed a proposal. After moving the original home aside, a restore verified 139 files, the original run at epoch 16, all 15 events, the handoff and blobs of 65,535 and 65,536 bytes. Live services and native Windows remain unverified.

## Run receipts

Graph execution and replay use the same task prefix. Autopilot requires its frozen dependency edges, projection policy, backend and timeout bindings, archived round references and review provenance. Workspace capture seals the Git path inventory and evidence names before rendering the report. The observer verifies the original attempt telemetry and the replay digest.

Linux source validation covered all 4,343 cases in 82 suites. After correcting three test fixtures that omitted the original dispatch budget, all 45 projection cases passed. The other suites used the same production source. In total, 4,322 passed and 21 required native Windows or additional tools. Preset synchronization, both code maps, Ruff, Pyright, architecture and governance checks passed. Twelve module limits decreased and two modules fell below the general limit.

Initial checks exposed an oversized event consuming a sequence number, a completion racing STOP during archive recovery and incomplete test receipts. Independent checks compared captured paths with Git for renames, binary changes, permissions and clipped patches. Recovery tests rejected an unsupported outcome journal, missing budget and unbound verification retry. Live providers and hosted CI remain unverified.

## Earlier source checks

Development admission freezes slice budgets. The host measures committed endpoints and checks complete workspace delivery for approvals, compaction and actionable trial claims. The initial source checks exposed abbreviated Git index lines and incomplete synthetic audit and runner inputs in the tests. After correcting those fixtures, all 32 focused cases passed, including frozen-cap mismatch and waiver replay.

Interrupted writers retain the original attempt identity and remain failed. Retry, wall extension and quota fallback retain the round start. The first combined run exposed a missing-state lookup and unintended custom-runner retry on changed trial HEAD. All 50 targeted checks passed after correction. The final six Linux source suites passed 750 cases with one dependency deprecation warning. A local provider substitute exercised stream failure, reviewer retry, audited waiver and handoff rejection after waiver removal. Ruff and Pyright passed. Live provider behavior remains unverified.

Use repeatable `--context-file` paths relative to the project. Above 64 KiB, a native Task MCP grant is required up to 8 MiB. The prompt lists headings or Python symbols. Large Python files use declaration-line hints. Set `inputs.problem_brief` with string fields `objective`, `measured_target`, `relevant_physics_summary` and a list of strings in `hard_constraints`. The blind proposer receives only the supplied fields. After two consecutive measured discards against the same head, check `ergora run status RUN --json` or the supervisor for `stagnation_advisory`. No child is launched. Source tests exercised CLI limits, compiled prompt isolation, diagnostic and invalid feedback, and reset on verified advance.

Run `ergora ops aggregate-evidence --archive-dir RAW --out-dir SUMMARY` with separate directories. The three summaries share 64 KiB. Numeric percentiles use linear interpolation. The output identifies omitted metrics and the first failing log in deterministic scan order. The reader skips links and stops above 32,768 entries per directory or 250,000 overall. Workspace review still requires a read of `workspace/ws-*.md`. Open the linked `INDEX.md` for individual artifacts. If the complete table exceeds 4 KiB, `CONTENTS.md` carries the full hashes and previews. The capture budget still applies to sampled bytes. Source checks exercised 500 ranks, log deduplication, sealed TSV queries and tamper rejection.

Native stdio checks exercised nested Git symbols, excluded paths, forged receipts and missing delivery. Retry checks covered combined and unknown token totals. New optimization runs retain four recent ledger entries per section and link older history by digest. Original archives remain authoritative. Token counts do not establish monetary cost.

Standalone graphs and Autopilot use the same sliding window. Both settle original completions before reserving newly ready work. The run retains the original prompt bytes, review requirements and operation identity. Current Autopilot admission freezes each resolved native leaf binding for dispatch, resume and retry. Earlier runs that recorded only routing selectors lack that guarantee. Local and Kubernetes job nodes require a selected root request, a shell grant and explicit tool permission. A missing submission acknowledgement never authorizes another create.

`LoopNode` bounds rounds, compares the selected metric, validates feedback through the experiment-card contract and checks the STOP fence. A Temporal workflow can wait or continue as new with its original identity and deadline. The registered finite selection retains its measured-prefix, no-effect skip, original-run and executor-reap checks at the experimental owner. Historical receipts and signed fixed-check hints are available through `ergora workflow plumbing graph`. [Operator guide](../training/controllers.md)

At `80b577c9`, compared with `24188dbd`, the number of top-level responsibility packages fell from 17 to 15. The cycle allowlist fell from 20 directed edges to four. The source import graph actually contained 12 cycle edges before migration and contains four afterward. The remaining component contains Agents, development and improvement. Both runtime and storage have zero outgoing package dependencies.

The focused integration run passed 335 cases. A real local Temporal server exercised worker replacement and continuation. SDK activation tests replayed ordered measured candidates, STOP and qualified no-effect skips. Kubernetes tests exercised a stubbed kubectl, including changed UIDs and pending Pod deletion. The independent integration review covered original clock and send boundaries, authenticated history, uncertain cancellation and verified native executor cleanup. Hosted CI, a live Kubernetes cluster and physical GPUs require separate evidence.

Final module verification for source tree `c7e6982fcc52e38e18525f4990ec2e4dd57057c5` recorded 3,827 passed, 21 skipped and zero failed. The full parallel run timed out in one simulated Codex version probe. The serial rerun of `tests/test_agents.py` passed. The aggregate counts each original case once. All 41 governance and 38 architecture checks passed. Ruff found no violations, and Pyright found zero errors across all 232 production Python files and across the governance target sets. The isolated wheel retained all 65 baseline preset files and reproduced all five complete compositions.

[Original finite-controller decision](https://github.com/inferiorMouse/Ergora/blob/c973f70a50f32ee579242a8a2d60895df9aad2e1/docs/architecture/decisions/0011-finite-training-cycle-controller-and-flock-veto.md)

## Review evidence recovery

A confirmed missing read or invalid trial response can be retried under the original budget. Uncertain native delivery pauses for reconciliation. Review packets account for provider notices before inlining a patch and include the source of pure renames. Capture checks file identity before and after reading and charges retained UTF-8 bytes.

Linux source tests exercised three interruption points around reviewer settlement, sibling-preserving retry, corrupted audits, uncertain cleanup, byte limits and frozen packet selection. Local provider fixtures used real Task MCP stdio. Live model behavior and original workload performance remain unverified.

The eight Linux source suites passed 755 cases for the recovery changes. The two provider transport tests now read the mandatory resources over stdio. The workspace fixtures also deliver operator evidence to the writer. Each pytest process used its own temporary directory after concurrent cleanup errors on shared storage.

Optimization summaries allow 2,048 Unicode characters. Each constraint allows 2,048 serialized UTF-8 bytes within the 32,768-byte response. Sampling reads names and directory types to select children deterministically. It checks full metadata for up to 128 children per directory and 2,048 across the tree. Factual reviewers retain custom operator notes. The engineering review model switch pins the opposite preset assignments at admission.

Focused Linux tests exercised the two feedback limits, the CLI note and model switch, frozen dispatch bindings, and sibling coverage beside a 300-file directory. Live services and native Windows remain unverified.

## Execution diagnostics

Doctor reports operation-specific isolation prerequisites. Active tool checks qualify a disposable CPU profile within the probe budget. Local black-box admission checks confinement and the worker rechecks the real mounts. Original Job output retains network and device controls. Observer readback derives cache and output counts without changing sealed telemetry and includes failed retries. Missing counters stay unknown.

Linux source checks passed 55 focused cases and 79 governance and architecture cases after extracting admission diagnostics. Preset synchronization, code maps, Ruff and changed-file Pyright passed. Physical devices and original workload measurements remain unqualified.

## Codex provider selection

The earlier warning let `troubleshoot-loop` start diagnosis before a downstream Codex leaf ignored a custom provider. Linux tests now verify zero dispatches with and without an API key. Local Codex command fixtures checked explicit custom and built-in routing, inference-only filtering and failure guidance when the user configuration changes after admission. The receipt retains the ignored-provider flag without the provider name or path. The Autopilot, model switching, preset and governance suites passed 369 tests. Another 41 adapter, graph and recovery tests and 35 architecture checks passed, along with preset synchronization, Ruff and production Pyright. Live provider access remains untested. [Operator guide](../operations/autopilot.md)

## Planning each round

The planner reads the retained commit and a separate capture of the last settled trial. The experiment ledger keeps operator constraints, prior results and verified falsifications in the prompt. The executor works on the live tree with a time allowance that reserves up to two minutes for capture and teardown. Final acceptance and handoff identify the retained commit even when the final trial was discarded.

Linux source tests used a local command fixture and Task MCP to verify recovery after reset, evidence reads and handoff across four rounds. A ten-round test exercised prompt limits. Live training, model quality and hardware gains remain unverified.

The earlier release kept an explicit `inputs.repo_view` pinned for planning. Reviewers inspect the current candidate independently. Without workspace authorization the scheduler pauses before planning or diagnosis. Extending the round budget retains upstream attempts according to the preset and preserves reviewer attribution for automatically reused objections.

A local model command fixture and the real Task MCP reader reproduced four calls over two rounds before the change and six afterward. Linux source tests verified refresh, explicit pins, the planning view after rollback, observer replay and handoff export. Live model quality and hardware speedups remain untested.

A workflow with a workspace directory but no shell grant reproduced a premature planner call. The scheduler now checks the executor’s authorization before dispatching a workspace reader. After manual approval, observer readback and handoff inspection verified five distinct attempts for an extension and six for a full revision.

## Workspace views and bounded evidence

Admission previously accepted a standalone clone at the registered commit. Four regression cases reproduced the mismatch before the fix. The host now checks the Git common directory for automatic baselines and downstream candidate views, then checks it again when binding the view. The [operator guide](../operations/autopilot.md#frozen-files-and-repository-inspection) explains the checkout requirement and capture notices.

The Linux source checks passed 160 preset, governance and workspace cases, 67 architecture and projection cases and three Task MCP cases. They covered replacement of linked worktree metadata, artifact-only review, both evidence collectors, exact limits, clipping and unreadable files. Isolated Task MCP tests used the checkout fixture after an older installed schema rejected the current scope. Preset synchronization, Ruff and production Pyright passed. The external execution contract was checked in compiled prompts. Live cluster execution and trusted adoption remain unverified.

## Operator evidence and selective revision

Two Linux source cases used an isolated Task MCP reader and local model CLI fixtures. One supplied a review packet with a diff above 320 KiB. The other supplied a single UTF-8 evidence file above 320 KiB. Paged reads reproduced the original bytes and handoff inspection verified their receipts. Text-only and mixed routes rejected the same inputs. Replacing the stored evidence blob invalidated readback.

A required reviewer requested changes on the seven-leaf specialist workflow. The second round dispatched synthesis and review with feedback. Five earlier attempt IDs survived manual acceptance and handoff verification. The Observer counted nine distinct attempts. Receipt replay rejected a revision record missing a retained attempt. The metric-loop checks also exercised a new local measurement while retaining a completed planning leaf.

The requested Autopilot, review packet, composition invocation, preset and CLI suites passed 758 cases. Timeout, round storage, graph loop, CLI/TUI, governance and architecture checks added 282 passing cases. The timeout and graph loop rerun exercised the updated extended-retry expectation and local Temporal worker replacement. Ruff, preset synchronization, production Pyright and the diff check passed. Full Pyright reported the same 64 test diagnostics on the starting revision and the working tree.

Follow-up regression tests reproduced three failures. The Antigravity audit accepted a hook denial carrying tool output, missing evidence raised a filesystem exception, and saving an unnamed Supervisor config lost the distinction between an omitted mode and explicit `text-only`. The corrected stream audit checks the step index, denial type and message, and attributes an unresolved attempt to `step_update`. Evidence readback verifies the SHA-256 before decoding a bounded, finite JSON list. Both Supervisor config-loading paths preserve the mode declaration when saving a profile.

All 788 selected Linux source cases passed, including the 13 Supervisor cases and local Temporal worker replacement. Task MCP skipped closest-match lookup for a long unknown URI and bounded the displayed path. Specialist revision used the public preset catalog. All 16 affected version references across six bilingual guide pairs matched the bundled catalog, and both documented positions for `--repo-view` parsed correctly. Ruff, Pyright on source and CI targets, preset synchronization, bilingual documentation, public-repository hygiene and the diff check passed.

## Frozen inputs and run decisions

A read-only leaf can use a commit-pinned Task MCP view and read or query spilled context from its original run directory. An owner reservation records the planned grant digest. Settlement and handoff inspection reopen the native input, scope, advertised tools, access audit and cleanup receipt for the original parent, leaf and round. Linux owner runs require the native clock and runner and a manual final decision.

The packet supplies the request for the registered hotspot analyzer. On Linux, native Autopilot books leaf timeouts above 3,600 seconds against the run wall grant. The reservation binds the attempt and prepared input to the deadline on the original boot. Same-round retries use the remaining run budget. External action cards bind the selected request before dispatch. A verified stall can consume an authorized diagnostic round. Exhausted grants require an operator decision. [Operator guide](../operations/autopilot.md)

On Linux, 11 regression cases failed against `23acff67` and passed with the lesson and Observer changes. They exercised retries at synthesis reservation and card insertion, mixed-backend recall, read-only analyzer receipts, and exact prompt capacity at admission and downstream dispatch. Both capacity cases exported the accepted handoff. A separate SQLite contention test verified that a retry can invalidate the observation while the card writer waits.

## Package boundaries and observer replay

The package graph has zero nontrivial strongly connected components and zero cycle edges. Both storage and runtime have zero outgoing package dependencies. Agent review requests use development's source packets. Improvement reads original Agent artifacts through the evidence package and validates results against Agent definitions.

Benchmark successor verification reads the original design and review Agent receipts. Observer replay takes its graph receipt's digest from the inspected baseline or candidate manifest. Training evidence reads MLflow directly. The source seal includes the MLflow reader and the relocated review and evidence modules.

The import cycle and six observer cases failed before the changes. All 16 observer workflow cases and all 41 governance checks passed afterward, including both source-seal tiers. The MLflow tests cover disconnects, malformed chunking, incomplete pagination and duplicate run identities.

The final Linux run passed all 1,890 cases across 22 test files, including the ForgeKernel, mini-swe-agent and local Temporal cases. Tool receipt readback rejected both design and review leaves relabeled as tools. Ruff passed on source and tests. Pyright reported zero errors on production and all modified tests. Independent review covered the source changes and the relabeled-leaf regression. The verified Git trees are `eed6627e6be2416a57fa2d226d70c2a86bd555c6` for `src/` and `7cc282dc77bff94f7922ec0a8ae5e92535e6f128` for `tests/`.

## Receipt-backed specialist rounds

At `e8151c74`, the specialist benchmark tests exercised a local CPU driver and a simulated Kubernetes boundary. A reviewer score of 400 conflicted with the original measurement of 110, so the incumbent stayed at 100. In the ceiling case, six ordinary jobs and one diagnostic stopped the loop in round seven of nine. Reopening the run and exporting its handoff preserved the card without submitting another job. The package-boundary and replay checks above belong to `67e8f233`. [Benchmark operation](../operations/autopilot.md)

## Benchmark round feedback and handoff

The benchmark prompt shows the encoded design response and identifies the successor separately from the candidate that produced the score. A malformed design stops before reviewer dispatch. Later prompts carry the original seed receipt, paired baseline mean, relative tolerance and window digest. A failed leaf leaves the last committed verdict associated with its round. Accepted handoffs carry the stop reason and incumbent from receipt replay, including when the round limit ends the run.

A cross-revision check reopened an original handoff with its stored digest, exported a new handoff from the same accepted run and verified both packages. A paused second-round review resumed with the original seed receipt and committed `max_rounds`. Earlier packages retain the fields covered by their original digest.

The five source suites passed 476 tests and skipped the optional Temporal worker replacement. That test passed separately with the local Temporal CLI. The benchmark regressions used a local CPU driver. Independent review checked the response contracts and receipt replay.

Ruff and Pyright passed on the requested targets. The repository complexity checks and all changed Python files passed. Applying the same complexity rules across every source and test file reported 516 existing violations, down from 521. Top-level package cycle edges and cross-package private imports both remained at zero.

During a diagnostic round, the designer receives the SHA-256 of raw stdout for `physical_bottleneck.evidence` and the canonical digest of the sorted candidate list. The reviewer receives the normalized card digest and the results of checking the same round's original design and Job receipts. The scorer recomputes these checks and requires an explicit reviewer approval with matching card and stream digests.

Offline replay of an archived GPU diagnostic reproduced the original card digest and identified the whole-Job digest in its evidence field. Changing that field to the original stdout digest in memory cleared the provenance error. The archived decision remained `review_rejected`.

All 500 cases in the six selected source suites passed, along with Ruff and Pyright. With a local CPU driver, a text-only reviewer echoing the host digests reached `ceiling_reached` on approval. An explicit request for changes with the same digests produced `review_rejected` and no card. A reviewer that approved only a valid fallback reached the round limit with no certified ceiling.

## Operator decisions and route previews

Supervisor chat accepts approval only with the pending card’s decision ID. The CLI returns status 1 and a JSON reason for a blocked execution preview. Graph previews use the same routing selection and preflight as dispatch. The console offers the restricted modes declared by each backend. The CLI lists bundled shared Skills alongside the available presets and project Skills.

The research CLI continues to collect and review source snapshots. Skill candidates can be imported, evaluated and adopted. The research scheduling and automated Skill search commands have been removed. Existing optimization rows retain their original SQLite schema. Job ZIP verification and attested Autopilot JSON verification use their respective CLI commands.

The Linux source checks passed 2,047 distinct tests across 32 files after rerunning both Pyright governance checks. The live graph worker replacement test requires a local Temporal CLI. The native unsupported-platform service test skips on Linux. Ruff, the strict bilingual site build, the publication scan and the acyclic package check passed. Full-tree Pyright reported the same 32 test and fixture diagnostics as the baseline at `4f139483`.

A database created by that baseline reopened with its original optimization row and passed SQLite integrity checking. The graph reader verified the original configuration digest and published registration. Project diagnostics reported the retired bindings as unavailable. The console picker was exercised against the backend catalog for all three restricted modes.

## Immutable round history

Each full or partial revision archives the original node states and feedback under the run's `rounds/` directory. The coordinator publishes canonical JSON exclusively and syncs the archive before committing its reference in the run state or owner receipt. That implementation kept a separate owner projection and a small display file. Each archive read is bounded by the 2 MiB limit for a single live run state.

Run loading verifies each reference's path, raw SHA-256, canonical SHA-256, round and metadata before exposing the archived entries to callers. Owner reservation recovery and handoff replay authenticate the original projection. Historical inline projections retain their original state and packet identities on inspection.

The Linux storage stress test exercised 25 full and 25 partial checkpoints with eight leaves each. The 50 archives contained 2,736,763 bytes and the final display file occupied 27,967 bytes. The stress test drives the storage and checkpoint functions directly. The profile admission limit is 20 rounds.

A cross-version check created two accepted two-round runs and their handoff packages at `4f139483`, one with owner receipts and one without. The new reader reopened both original packets, preserved their complete file hashes and state digests, and verified the original owner head. Additional checks interrupted a second-round reservation during the transition from inline to compact history and exercised STOP against the original Job UID after an archive was removed.

All 405 round storage, Autopilot, handoff and governance tests passed on Linux. The CI runner suite passed 71 cases. The benchmark and observer suites passed 235 tests with one optional skip. The file and portability suites passed 97 tests and skipped six. The Windows API fixture checked the no-follow directory flags, handle release and cleanup. Native Windows execution remains unverified. Ruff passed, with zero top-level package cycles. Full Pyright reported the same 32 diagnostics in unrelated tests as the baseline, with zero diagnostics in production or changed test files.

## Adapter telemetry and inactivity

Composition run inspection checks the attempt’s telemetry receipt against the recorded digest, then decodes the original provider artifact again. Observers use a provider total or the exact sum of documented counters when all required terms are available. The `cache_included_in_input` field is true for inclusive Codex input, false for the separate cache buckets reported by Claude Code, Antigravity and DeepSeek, and null when the semantics are unknown. Missing counters and ambiguous model identities remain null. The mini-swe-agent trajectory supplies a response model when present. Its normalized LiteLLM token counts lack a provider provenance marker. Historical Codex runs can still be read from their original JSONL.

Live subscribers receive the attempt ID, backend and monotonic observation time. The process owner watches stdout and stderr growth and accepts fresh SDK notifications from the per-attempt event file during silence. Cancellation, policy stops and the wall deadline retain their original process-tree cleanup.

The telemetry, Agent, governance and handoff suites passed 420 tests and skipped eight, including all 27 telemetry cases among the passes. All 228 composition invocation cases and 31 selected observer cases passed. The combined telemetry, process, stage-timing and DeepSeek run passed 164 and skipped four. An early one-second cancellation fixture expired before its child wrote a PID. It passed in isolation and in the completed Agent suite.

Independent review checked the provider wire formats and the original process and artifact boundaries. Configured Ruff and scoped Pyright checks passed. The top-level package graph has zero cycle edges. Applying all five additional complexity rules to the complete modified Python files reports 59 findings, down from 61 at the starting revision. All 59 occur in functions already flagged for the same rule. These checks exercised local processes and provider fixtures.
