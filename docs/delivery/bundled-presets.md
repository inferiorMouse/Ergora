# Bundled presets

English · [简体中文](../zh-CN/delivery/bundled-presets.md) · [Current plan](../PLAN.md)

## Forge and structural replay qualification

Forge and [structural RSI](../improvement/retrospectives.md#grade-faulty-cases-and-clean-controls) require a target success per objective in each repeat before comparing cost. Review replay uses the frozen Agent contracts for schema, axis and verdict checks. Both evaluators check physical execution receipts across the trial. Historical selection checks preserve the certified evaluator and oracle identities. The council premise digest covers all supplied keys, including repository and grant pins.

The original implementation at `d510a59f` accepted three wrong-axis replies and promoted an all-preserve proposal at equal 0.5 quality. The original Forge Skill change also left its workflow and catalog pins stale. Syncing both pins advanced the workflow to `2.0.9`.

Independent review found that a summary could contradict an approval, nested exports could lose the reviewer's identity, and shape checks or clean decisions could earn target credit. It also found that a manifest alone did not identify a runtime configuration. After correction, direct and nested all-approve trials retained costs of 60 and 30 with no winner. Reusing execution receipts under a different runtime failed even with the same manifest.

Independent review verified the corrections based on `d510a59f`. In that batch, 534 tests passed across Forge, structural replay, RSI, council premises, evidence reports, topology and architecture. An additional 109 production review contract and axis tests passed, along with 34 research, council, Forge, preset and documentation tests. Ruff found no errors in 16 changed Python files. Pyright reported no errors or warnings in eight source files. All 472 Python files were analyzed with no module, package or directory dependency cycles.

These results cover the original source fixtures. The current [observer](../improvement/retrospectives.md#observe-a-completed-run-and-verify-a-proposed-workflow) also supplies the run's frozen leaf projections.

## Step 8B

### Forge and its host check

Install `template-forge` and give [Autopilot](../operations/autopilot.md) a clean Git workspace. The offline author `root/author-and-pack` can prove unchanged reuse, simplify an existing package or deliver a pinned closure. Keep rationale under `notes/` in the evidence drop. The independent offline auditor `root/adversarial-stress-auditor` initially sees host observations and an opaque inventory of submissions. It can request specific raw items. Author tests remain exploratory. Neither commentary nor a favorable review can certify the product.

1. At startup configure a trusted `acceptance_command` with `isolation: detached-worktree`. Verify the materialized package, dependencies, locks and effective permissions at the clean writer commit. On success return an untruncated JSON object on stdout containing `product_inventory` (the installed product pin map) or its canonical `product_inventory_sha256`.

    For data-only inspection, set `read_only_detached: true` inside `acceptance_command` and use the exact host `sys.executable`, `-I`, `-B` and an absolute external Python script as `argv`. Admission pins the script. Stage a complete library first because no path is writable. Landlock ABI 1–3 relies on read-only seccomp for network denial. ABI 4+ adds Landlock TCP controls. Ordinary acceptance still requires ABI 4+. Packaging cannot authorize trial measurements.

2. Supply a trusted Python `counterfactual_provider(scope)` through Autopilot's `StartOptions` or on advance, decision or retry. The host supplies `run_id`, `round`, writer `leaf`, `attempt`, `head`, `workspace_sha256` and `product_inventory_sha256`. Construct a [`ComparisonManifest`](../../src/ergora/improvement/template_forge_eval.py) for that subject with independently staged arms, frozen cases, grant, runtime, grader and budget. Return `HostComparison(manifest, stages, key, runner=runner)` or supply `archive=original_bytes` for the matching authenticated execution. Keep the key, hidden controls and grader outside agent grants. The [host fixture](../../tests/fixtures/autopilot_support.py) illustrates the interface with a synthetic workload.
3. The scheduler verifies the detached capture and the current clean HEAD before reserving an auditor ticket or freezing its input. It records the comparison request and reserves wall time before execution. A CLI run without a host provider or matching sealed check stops at `host_check_required`. Supply the missing check through the host API. A failed comparison requires revision or abort. Ordinary human approval cannot replace `template-forge.counterfactual`.

Keep the original grader logs through settlement. Recovery charges an outstanding reservation once and reopens the original sealed archive. If the grader's process tree lacks confirmed cleanup, the run stays in `needs_reconciliation` even after STOP. Resume with the original cleanup receipts and comparison evidence. The scheduler never resends a recorded comparison request.

The auditor checks the package, reuse proof, controls and a matching `host_verified` receipt with `certifies_candidate=true`. Settlement, cold inspection and handoff verify the dispatched and latest receipts against the original archive, comparison manifest, verdict, winning arm, inventory and digests. A different archive with identical inventory, a later failure in scope or an earlier attempt at the same HEAD cannot certify this attempt. RSI publication and retry must identify that same winning product. Human adoption remains separate.

A composed check resolves one transitive writer from the frozen graph. Revisions restart the affected writer and its required reviews. Forge returns to `root/author-and-pack` with the same dossier and no new discovery.

### Optional design council

Use `ergora-design-council` for independent proposals before a new workflow, topology change or redesign of authority, isolation or verification. Without a dossier, preview and `run_started` may recommend it before author spend. The advice requires no acknowledgement. With a Forge configuration and detached verifier in `forge.yaml`, choose one of the following starts.

```bash
ergora workflow autopilot start forge.yaml --preview
ergora workflow autopilot start forge.yaml --with-design-council
ergora workflow autopilot start forge.yaml --evidence-file ./design-dossier.json --no-advance
```

Preview runs no agents or research. The composed start runs the council before freezing Forge. For a separate run, use `workflow: ergora-design-council` and retain the file at `design_dossier.path`. Supply that file through `--evidence-file`. Import verifies the dossier digest, original project, receipts and source evidence even if the file was renamed. Writer and council runs reject whole dossiers and untrusted research documents in task inputs, context, carried blockers and operator feedback. An unavailable family or a failed council stops composition.

The two read-only inspectors use distinct model families. After Skill selection, filtering, spill and fitting, the host compares `common_premise_digest` across the actual brief, repository OID, authorized inventory, grants and neutral card digest. Critics receive no peer responses or default lesson recall. `--council-neutral-lessons` allows identical factual cards. Compare deletion and reuse with existing helpers, installed tools and maintained packages. Record official versions, fit, maintenance, licensing and offline availability before proposing new infrastructure.

For a focused second exchange supply `--council-disputes disputes.json`. Use `--council-round-one FILE` to reuse an opening dossier. Each claim covers `authority`, `correctness`, `capability` or `cost` and cites a committed file, research snapshot reference or proposal output digest. Keep the original proposals and any remaining disagreement.

```json
[{"category":"authority","claim":"Check which step needs write access","references":["README.md#L1"]}]
```

`--council-url` and `--council-query` request optional public research on the host. Outbound filtering stays active even with private-enabled defaults. Bounded excerpts retain their URLs, snapshot references and truncation markers. Web evidence stays `untrusted_external_evidence` with `execution_authorized=false`. The dossier grants no control over commands, graders, permissions, budgets, destinations, credentials, keys, trust anchors or adoption.

| Material and effective writer isolation | Handoff |
|---|---|
| No web evidence | Continue under existing grants. |
| Web evidence with filesystem, credentials and egress enforced | Attach the sealed dossier to the writer. |
| Web evidence with advisory isolation, including `current-container` | Inspect the dossier and policy at the pre-writer `node_checkpoint`. The decision binds both. |
| Same advisory policy with explicit `--trust-advisory-writer-egress` | Continue with recorded residual risk. Advisory shell egress stays advisory. |

## Test governance Phase 1

Development and engineering review presets now share evidence requirements for blockers and restrict new structural findings on follow-up. Generic reviewers use portable graph and collection rules. Rollback request and CLI replay checks run independently of optional HTTP dependencies. [Best practices](../operations/best-practices.md) covers workflow selection, large changes and audited decisions.

[Source gates](../architecture/testing.md) enable strict expected failures and narrow `PT011`. The temporary baseline records 53 long tests, 239 private patches across 150 targets (including 14 injections across 9 reviewed targets) and 178 unchecked exception assertions across 42 files. Cleanup must shrink the baseline.

The hygiene visitor checks direct and aliased imports of `pytest.raises`. [Round 3 verification](graph-execution.md#plan-a-round-3-remediation) records the full rollback suite in both dependency environments and identifies the skipped cases. Later sections retain their original historical results.

## Review and recovery

Engineering review binds the response contract to an exact bundled definition or a custom workflow declaration. Follow-ups preserve the reviewer path for each unresolved blocker. Automatic acceptance and handoff verification check all prior blockers. Planning and budget accounting share a Git inventory and classify edits during renames by destination path.

Linux source checks passed 2,499 cases across 31 suites with 12 skips. All 1,374 cases in the 17 review, workspace, preset and governance suites passed. Native process fixtures covered retry deadlines and metering after a stream interruption, a one-byte gap in workspace reads, audit corruption and handoff rejection after waiver removal. Initial checks exposed complexity violations, a catalog dependency in standalone compilation and missing receipts in test fixtures. After correction, preset sync, both code maps, Ruff and full Pyright passed with unchanged module ceilings. Skips require additional tool installations or native Windows. Live services and hosted CI remain unverified.

## Catalog integration

All 1,248 cases in 14 Linux source suites passed. The seven presets retain the engineering review bundle and its optional security Skill. Architecture checks reject retired catalog keys, standalone presets and the removed render policy. Nine module ceilings decreased. Preset sync, both code maps, Ruff and changed-file Pyright passed.

Two Task MCP cases initially failed on a long socket path and a captured stream descriptor. All 158 passed in collection order with shorter temporary paths. Four additional console checks passed after the starter began explaining how to authorize a writable worktree. Hosted CI and live providers remain unverified.

## Choosing a preset

The catalog includes `dev-loop`, `troubleshoot-loop`, `engineering-review`, `training-optimization-loop`, `training-optimization-fork`, `evidence-report`, `ergora-design-council` and `template-forge`. Add a top-level preset only for a different graph topology, permission boundary or host projection or state-machine contract such as blind isolation or `revise_from`. When only domain instructions or templates differ, attach a shared Skill to the same graph.

See [retired presets](retired-presets.md) for migration. Attach `--leaf-skill root/author=ergora-optimization-report` to `evidence-report` or `--leaf-skill root/execute=ergora-training-flow-map` to `training-optimization-loop`.

Source checks covered installation, per-leaf attachment, blind isolation, Job scoring, receipt recovery and handoff. Shared temporary directory cleanup hit busy filesystem entries. Separate scratch directories isolated the test groups. Checks covered the revised callers and simulated read delivery. Extended default deadlines now require their original frozen policy. An installed fork with an unbound blind proposer fails before dispatch.

## Historical Skill and review prompt measurements

The catalog shrank from 96,170 to 4,322 bytes. Removing history alone eliminated 2,302 of the original 2,620 lines. The 13 shared and 10 embedded Skill entry points total 59,795 bytes, including the optional security review.

With the same short task, the measurement reviewer compiled to 10,262 bytes on the loop and 13,443 on the blind fork. Both fit the 16,000-byte regression limit. Actual task inputs remain subject to the run grant.

All 680 cases in the final seven source suites passed across isolated groups and focused reruns. They covered one-byte overruns, missing nested guides and scripts with arguments, unbound blind proposers and missing timeout policies. Another 20 Job benchmark, console and timeout checks passed. Preset sync, both code maps, Ruff and changed-file Pyright passed. Live model quality and training performance remain unmeasured.

## Opt-in compaction

On a development or troubleshooting loop use `--leaf-skill root/develop=ergora-mr-compaction`. Add `--leaf-skill root/review=ergora-mr-compaction` for independent review. Pin the original candidate and the compatibility contract. Check cumulative parity, surviving fault coverage and completion of the requested migration. [Compaction guidance](../operations/best-practices.md#split-a-large-merge-request)

`sync_presets.py --check` checks all Skills, files and pins. Use `--check --base REF` to compare against a specific commit. Add `--diagnostics` for advisory measurements of Skill bytes and repeated paragraphs. Source validation passed preset sync, static checks, 70 preset tests and ten focused checks. The duplicate paragraph fixture initially exceeded the byte limit. Shortening the fixture isolated the intended failure. Model behavior remains unmeasured.

## Engineering review

The integrated Linux source run passed 922 tests across governance, presets, packets, Task MCP, projections, Autopilot, handoff and fallback provenance. Focused follow-ups rejected incompatible blind grants and verified that scoped packet paths respect exclusions. See [offline checks and navigation](../review/materials.md) and [re-review](../review/invoke-and-aggregate.md).

Autopilot now supports cross-run engineering review, indexed patches and optional reads of the three frozen source views.

The four core Skills lead with invariants and retain concrete examples. Architecture checks canonical ownership and compatibility paths. Test review requires a surviving oracle before pruning coverage. The offline preflight suite passed 857 Linux source cases. Local CLI runs exercised three successive candidates, a disputed objection and independent verification. Matched Python, Rust and C++/CUDA model trials remain pending.

Engineering review can freeze offline preflight evidence and recommend an optional security Skill.

The importer accepts existing SARIF 2.1.0 and check JSON. Attaching a Skill supplies material within the existing leaf permissions. Linux source checks exercised the combined byte ceiling, stale and edited reports, and all four dispatched prompts. The finding contract passed 854 selected tests including corrected fixture reruns. No external scanner ran.

Engineering review requires a concrete trigger for each P0/P1. A malformed response or contradictory approval prevents acceptance.

Source checks exercised trigger validation, distinct counterexamples, sibling retention and replay. Original decisions remain visible. Live reviewer precision is unmeasured.

The CLI groups nearby positive lines for display within two lines of the first finding. Exact JSON results remain unchanged. Linux source checks passed 34 focused tests, 44 governance tests and nine preset checks. Live model behavior remains unmeasured.

[Autopilot](../operations/autopilot.md#route-and-recover-review-leaves) freezes the verification scope separately from the file list. The four required reviewers return JSON findings. The CLI warns about malformed results and combines exact matches for display while preserving each verdict.

Reordering the definition alone left the second dispatch unchanged because compilation sorted peers by ID. The preset now requests declaration order. With two slots, the dispatch log showed architecture and correctness first. The control workflow retained ID order. All 24 focused review tests and 145 workflow definition tests passed on Linux. Live provider cache hits and model behavior remain unmeasured.

The earlier `ergora-orthogonal-review@1.0.14` revision included `ergora-test-quality-reviewer@1.0.6` and canonical finding paths. It passed preset sync, Ruff, Pyright, 151 preset, governance and projection tests, 32 targeted Autopilot review tests and isolated defect and clean controls on Linux. Those results cover that revision only.

## Project Skills and optimization presets

[Autopilot](../operations/autopilot.md) freezes project Skills by digest and rejects extra Skills on blind proposers. The starter selects the optimization loop.

Linux source tests covered CLI and profile selection, resume after moving the project head and removing the original copy, and attachment access by selected leaves. All thirteen prior root bindings and twelve historical coverage bodies matched the previous bytes. A specialist handoff test exposed missing leaves and malformed coverage reaching the scheduler and loop classifier before validation. After correction, 22 focused handoff, workspace, blind proposal and Skill checks passed. Live model behavior and training performance remain unmeasured.

## Read-only admission

Task MCP grants `outline(path)` and `read(path, symbol=...)` with frozen repository access. Outlines carry no delivery credit. Symbol reads account for the exact bytes returned. Files are limited to 256 KiB and 512 declarations for structural navigation. Lexical fallback identifies only the declaration line. Repository pages share commit and kind fields where possible. Pass `compact=false` for per-entry metadata. The development, optimization and template writers receive the pinned workspace navigation Skill. Standalone Markdown flow maps may identify the frozen commit. Formal handoffs still require both digests.

The five Linux source suites passed 378 tests, including 156 Task MCP cases. Preset synchronization, both code maps, Ruff, changed-file Pyright and public content checks passed. Native stdio tests covered qualified symbol reads and byte accounting. Live model costs and workload gains remain unmeasured.

Autopilot and independent leaf calls prefer Task MCP when the selected backend and host support it. Admission explains any fallback to text-only. Required frozen evidence still needs a native Task MCP route. Standalone graphs and historical replay retain text-only execution.

The report author returns Markdown with an empty HTML field unless HTML is requested. Both troubleshooting leaves inherit the root-cause diagnosis Skill.

Linux source checks covered profile round trips, CLI and HTTP admission, frozen input delivery, workspace access, graph replay and installed preset resources. The focused mode and preset run passed 92 cases, and 26 selected Task MCP, projection and workspace cases passed. Preset synchronization, Ruff and production Pyright passed. Live model quality and token savings remain unmeasured.

## Current source

Grant a workspace with `--workspace-dir`. The `training-optimization-loop` writer, `root/execute`, selects and tests changes against the current incumbent using the experiment ledger. Only this leaf writes to the workspace. Milestones and final delivery go to the independent read-only `root/review`. See [measurement and advancement](../operations/autopilot.md#evidence-for-advancing-the-incumbent).

Install the optional fork with `ergora workflow install-preset training-optimization-fork`. The tool-free `root/propose` receives only the Problem Brief. Calibration restarts at `root/calibrate` and retains the blind proposal. Stay within the grant, compare against the actual incumbent and preserve the tested commits and matched evidence. Journal external effects before sending. The independent `root/review` audits the procedure. On inconclusive expiry, restore the incumbent. Procedural approval alone establishes no gain.

Install with `ergora workflow install-preset template-forge`, grant a clean `--workspace-dir` and arrange the [Step 8B host checks](#step-8b). Revisions restart at `root/author-and-pack`.

The current root `ergora-template-forge` carries the shared method at `skills/ergora-template-forge/SKILL.md` with a 262,144-byte material budget and `workspace-loop` runtime defaults. Live model quality and promotion require separate evaluation on the frozen suite.

Install `dev-loop` with `ergora workflow install-preset dev-loop`. Grant a clean Git workspace with `--workspace-dir` and supply the task and required checks. The `ergora-dev-loop` workflow uses `workspace-loop` defaults, a 262,144-byte material budget and `revise_from: root/develop`.

The `ergora-dev-implementer` agent uses its embedded development and refactoring Skill in `workspace-task-mcp`. It checks relevant callers under their actual configurations and saves raw command output in `$ERGORA_ROUND_EVIDENCE_DIR`. The evidence depends on what the task requires.

| Outcome | Evidence |
|---|---|
| Repair | A discriminating reproduction or equivalent evidence, a clean commit beyond the baseline and passing post-commit checks |
| Diagnosis | Requested observations, remaining uncertainty and a clean, unchanged HEAD |
| Blocked | A verified obstacle outside the writer's authority, the failure receipt, any separable work and an unblock condition |
| No change | A clean, unchanged HEAD and a passing baseline check demonstrating the requested behavior |

The required `ergora-dev-reviewer` uses read-only `task-mcp` to compare the task with the host's Git observations, captured evidence and frozen `repo/` at `round_end_head`. It returns `approve` or `request-changes` in `result.decision`.

Install `troubleshoot-loop` for workspace diagnosis, reproduction and repair at `root/develop`. The independent `root/review` checks the cause and fix. Both inherit `ergora-root-cause-diagnosis`. Revisions return to `root/develop`.

Historical baseline qualification (`template-forge@1.0.4`): all 144 source tests in the preset, model switching, architecture boundary and repository governance suites passed, and two consecutive preset installs from a locally built wheel reproduced the source closure digest.

### Per-leaf timeout grants

Profiles can set an idle limit and a hard deadline for a single leaf or a workflow subtree. Admission freezes each field with its source. The orthogonal review preset and its installed root both supply a 1,200-second idle limit and a 3,600-second hard cap.

A Linux test ran four independent native review processes in one batch. The two-second hard cap and one-second idle limit produced distinct timeout receipts. The two longer reviews finished. Recovery also dispatched the eligible siblings after an interruption left the shortest original reservation expired. Job tests verified the submitted intent limit and the source of a deadline exhausted before submission.

All 268 tests in the timeout, Autopilot and repository governance suites passed, including 32 timeout cases. The 16 selected owner reservation tests and 12 workflow tool lifecycle tests also passed. Ruff, the repository complexity checks and the public hygiene scans passed. The top-level package graph has zero cycles. Pyright reported zero errors in production code and the changed tests. Across all source and tests it reported the same 32 diagnostics as the parent revision in unrelated tests.

### Synchronizing bundled definitions

From the checkout, run `PYTHONPATH=src python scripts/dev/sync_presets.py --check` to see stale pins. Use `--write` to apply the diff. The helper compares materialized bundles with Git HEAD, increments the patch version of each changed definition that still has its released version, and updates dependent references and catalog pins. Use `--root DIR` for a copy and `--baseline DIR` to select a previously synchronized release tree explicitly.

Changing the shared optimization evidence Skill in a copy updated seven agents, four child workflows and one root. All six presets installed alongside the released versions. The specialist root retained its original coverage on historical lookup and a second write changed zero bytes.

The storage, evidence, composition, architecture and definition suites passed 1,000 tests with two skips. Native and storage identity tests checked fixed Unicode digests, the byte limit and nonfinite rejection. Ruff and full-source Pyright passed. The Linux Pyright run originally reported 32 diagnostics in test fixtures. The Windows cancellation fixture also passed static checking for Windows.

The final preset, agent, review packet, identity and governance run passed 369 tests with eight skips. Two earlier runs reached the one-second native startup deadline before the fixture recorded its child PID. The final run used a populated Python bytecode cache and the original deadline. A separate preset rerun passed after temporary directory cleanup returned a filesystem busy error.

### Review recovery and source evidence

A retry checks the original project, attempt ID, input digest and terminal failure under the run lock. Independent read-only review siblings can finish after a leaf failure. The attempt wall-time total includes recorded failed attempts after a retry. Task MCP preflight diagnostics identify the failed protocol stage and nested transport errors.

Packet context follows the candidate tree, or the comparison tree when the file was deleted. The summary names the selected revision, path, attachment and digest. Logs retain their original bytes and unverified status. A conflicting declared HEAD produces an admission warning.

At that release the flow-map root was 1.1.4 and the orthogonal review root is 1.0.5. The flow analyst receives the machine-readable payload contract. Reviewers can supply structured findings for grouped CLI display. The host identifies its own workflow-port scope in newly prepared operator inputs.

Re-reading three sealed packets reproduced the explicit context file and all three original logs byte for byte. Only the log declaring another commit produced a HEAD warning. For a five-attempt run, the journal summed to 403,780 ms including the timeout. Its four completed outputs accounted for 253,726 ms.

The ten selected source suites passed 832 tests. Additional composition, document, event-reader and platform checks passed 262 tests with five native Windows skips. Installing, previewing and freezing the flow map reproduced the newly illustrated manifest, and three terminal-demo tests passed. Independent review checked retry isolation, archived input identity and both packet transports. Live model recall on the revised prompts still needs measurement.

Ruff and the repository's complexity targets passed. Pyright reported zero errors across production code and the changed tests. Applying the same complexity rules to every Python source and test reported 507 existing violations, down from 508 at the baseline. Architecture checks found zero top-level package-cycle edges and zero cross-package private imports.

### Earlier specialist measurements

The specialist root advanced from 1.0.2 to 1.0.3. With each root's published permissions and limits, compiled static material across seven leaves fell from 75,563 to 55,869 bytes. Training flow mapping fell from 10,236 to 6,944 bytes, evidence reporting from 9,012 to 6,196 and optimization reporting from 24,430 to 18,303. That release retained earlier coverage for handoff verification.

All 933 source tests across 11 modules passed, including frozen preset closures, task MCP, Autopilot handoff and recovery, governance and architecture checks. The handoff regression cases replace a file with identical bytes during the read and verify that its changed identity is rejected. Ruff and Pyright passed on all 12 changed Python files. Independent review checked the staged implementation and the corrected scheduler interruption test.

## Earlier catalog verification

All 72 preset and package tests passed. They exercised directory and ZIP synchronization into empty stores, corrupted shared sources, all seven specialist leaves, subset selection and all four required engineering reviews. Both historical roots resolve the original coverage body at `47d15f6f3c2f9b0d86700e2b202121bc00e907d556d2308cf2b5a5b14a73d502`.

An installation of the locally built wheel reproduced all five catalog entries and the complete digests, file inventories and resource declarations of all 14 agents and nine workflows. The pretraining and posttraining review Skills are available as standalone trees. Independent review also rebuilt the original standalone and nested candidate-check reviewers and verified their original task inputs and permission ceilings.

Ruff passed. Pyright found no errors in the changed production files. Across the changed Python files it reported 111 pre-existing test and fixture diagnostics, down from 124 at the parent revision.

Across 52 affected and related test modules, 3,491 distinct source tests passed and 15 platform or optional-tool cases skipped. Some cases passed on isolated reruns after temporary-directory cleanup errors or native timeouts. The one-second native startup case and the concurrent Temporal acceptance case also failed intermittently on the parent revision. Reruns retained the original deadlines and assertions.
