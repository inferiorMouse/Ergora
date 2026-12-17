# Bundled presets

English · [简体中文](../zh-CN/delivery/bundled-presets.md) · [Current plan](../PLAN.md)

## Slice 3A

Forge and [structural RSI](../improvement/retrospectives.md#grade-faulty-cases-and-clean-controls) require a target success per objective in each repeat before comparing cost. Review replay uses the frozen Agent contracts for schema, axis and verdict checks. Both evaluators check physical execution receipts across the trial. Historical selection checks preserve the certified evaluator and oracle identities. The council premise digest covers all supplied keys, including repository and grant pins.

On Track R1 the original code accepted three wrong-axis replies and promoted an all-preserve proposal at equal 0.5 quality. The original Forge Skill change also left its workflow and catalog pins stale. Syncing both pins advanced the workflow to `2.0.9`.

Independent review found that a summary could contradict an approval, nested exports could lose the reviewer's identity, and shape checks or clean decisions could earn target credit. It also found that a manifest alone did not identify a runtime configuration. After correction, direct and nested all-approve trials retained costs of 60 and 30 with no winner. Reusing execution receipts under a different runtime failed even with the same manifest.

Independent review closed all findings in this batch. On Track R1 (`d510a59f`), 534 tests passed across Forge, structural replay, RSI, council premises, evidence reports, topology and architecture. An additional 109 production review contract and axis tests passed, along with 34 research, council, Forge, preset and documentation tests. Ruff found no errors in 16 changed Python files. Pyright reported no errors or warnings in eight source files. All 472 Python files were analyzed with no module, package or directory dependency cycles.

The source tests supply the original run's frozen leaf projections. The Autopilot observer still needs to expose those projections for CLI observation in Slice 3B. Live model quality, GPU performance and council dispatch remain outside these checks.

## Step 8B

Both leaves of `template-forge@2.0.8` inherit a 3,068-byte core with packaging and subtraction cards on demand. The author selects bundled maintenance or external packaging. Standalone calls retain the proposal port. Autopilot strips persuasive prose, so the auditor corroborates four claims from `claims.json` against frozen files and receipts. Reuse requires complete coverage and a clean, unchanged HEAD. Author smoke tests carry no qualification authority.

### Host counterfactual checks

1. Launch with `checkpoints: {root/author-and-pack: {mode: human, when: after}}`. Configure `acceptance_command` at startup with `isolation: detached-worktree` to check the materialized workflow, preview grants, lock and sync availability. The auditor verifies the sealed workspace receipt’s `acceptance_check` in **Host Acceptance Command Summary** in `workspace/ws-*.md`, including the command, candidate HEAD, result and workspace integrity. Alternatively, run those checks independently in a detached worktree during the pause and use `record_host_check_receipt` to record a separate packaging check. The auditor verifies its latest `host_verified` entry in the Reviewer Factual Manifest for the same round and HEAD, including the check scope and `certifies_candidate=true`. The counterfactual receipt alone covers behavior. Stage read-only before and after workflows and their respective `deps/<kind>/<digest>` closures outside agent grants.
2. In the [evaluation module](../../src/ergora/improvement/template_forge_eval.py), construct `Binding` from independent run, leaf, attempt, round, HEAD, installed product pins (map each `kind/id/version` in the after closure to its digest), workload, model, routing, grader and defect identities. Call `HostRunner.run` with a trusted grader command. Each of four invocations reads JSON with paths, binding, digests and case from stdin. Keep the answer key separate from downstream execution. Return only `decision`, `defects`, `violations` and nonnegative integer `cost_micros` on stdout. Retain the sealed bytes and private logs.
3. While paused, authenticate with the host-only key through `host_check_receipt` and call `record_host_check_receipt(state, binding.run_id, receipt)`. Resume only after recording the receipt. The grader requires a change request identifying the planted defect and approval with no defects on its clean twin. The host projection derives `certifies_candidate` for the current round and attested HEAD.
4. Pin the authenticated archive SHA-256, expected binding and witnessed incumbent digest in trusted offline `verify.py`. Keep the key on the host. Call `verify_counterfactual_archive` with `expected_role="before"` only for the incumbent in replay mode. Use `"after"` for the candidate and always for control. A behavioral miss returns false. Invalid evidence raises. Reuse of identical trees requires both arms to meet the grading criteria.

The auditor checks `template-forge.counterfactual` against the installed product inventory. Settlement and completion verification compare the dispatch snapshot with the latest receipt for that writer, attempt, check, round and clean HEAD. Both must certify the same `product_inventory_sha256`. A later failure blocks completion without rewriting the snapshot.

Run `python -m pytest -q tests/test_template_forge_mutants.py tests/test_template_forge_eval.py` for the local grader, replay and handoff fixtures. The isolated replay case requires Linux Landlock. The [workspace loop tests](../../tests/test_stage2_workspace_loop.py) cover receipt changes during review. Live model quality, held-out transfer and human adoption remain open.

**Sibling Sweep** used `rg -n 'template-forge\.counterfactual|presets\.json|sync_presets\.py' src/ergora/data/presets -g 'SKILL.md' -g 'instructions.md' -g 'workflow.json'`. Across all seven presets only the forge auditor and its workflow require the check. No core Skill references either repository file. `rg -n 'verify_counterfactual_archive\(|_can_auto_accept\(|verify_completed_final_decision\(|apply_final_decision\(' src tests/test_template_forge_eval.py` located the offline verifier, settlement, checkpoint release, final approval, observer and handoff paths. These share the direction or receipt checks at their respective boundaries.

### R2 review fixes

For template evolution, the RSI launch arguments pause at `--human-gate root/adversarial-stress-auditor`. Record the current round's host receipt before resuming. Its inventory digest comes from the verified after bundle. Code repair keeps its existing arguments.

In a composition, each required host check binds to one transitive workspace writer with a different Agent reference. A top-level workspace loop still requires one writer overall. Every `revise_from` and `revise_routes` target must rerun all reviewers with required host checks. An after-node revision cannot retain a completed reviewer with such a check. Earlier snapshots remain immutable.

Regression fixtures cover two-branch compilation, partial revisions, the launch gate, inventory mutation, settlement against distinct writer commits, frozen leaf tampering, invalid reviewer placement and malformed digests.

**Sibling Sweep** used `rg -n 'len\(writers\)|required_host_check|_archive_round\(' src/ergora/{definitions,autopilot}` and `rg -n 'template_evolution|template-forge.*--no-advance|product_inventory_sha256' src/ergora`. Of seven presets, only Forge declares this check. Settlement and completion share the writer resolver. Selective and node revisions check retained reviews, while rollback resets every leaf. Both RSI builder paths and the receipt producer, projection and completion checks were compared. No additional affected siblings were found.

### R3 and R4 review fixes

Dispatch, acceptance, handoff export and inspection compare each saved `depends_on` list with the flattened frozen manifest. They reject any `leaf_depends_on` key on a saved leaf before resolving the upstream writer. The host extracts `writer_leaf` and `writer_attempt` from the authenticated archive and checks them against the workspace receipt’s `instance` and `agent_run_id`. Every required check needs both fields, even for a single writer retrying in the same round at the same HEAD. Ordinary checks can still apply to the entire run. Only a later receipt in the same scope can supersede an earlier one.

Run `python -m pytest -v tests/test_stage2_workspace_loop.py -k 'composed_forge or dual_forge or single_forge'` to exercise dependency tampering during approval and handoff, late failures across branches sharing a HEAD, unscoped checks and writer retries.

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

The seven presets are `dev-loop`, `troubleshoot-loop`, `engineering-review`, `training-optimization-loop`, `training-optimization-fork`, `evidence-report` and `template-forge`. Add a top-level preset only for a different graph topology, permission boundary or host projection or state-machine contract such as blind isolation or `revise_from`. When only domain instructions or templates differ, attach a shared Skill to the same graph.

See [retired presets](retired-presets.md) for migration. Attach `--leaf-skill root/author=ergora-optimization-report` to `evidence-report` or `--leaf-skill root/execute=ergora-training-flow-map` to `training-optimization-loop`.

Source checks covered installation, per-leaf attachment, blind isolation, Job scoring, receipt recovery and handoff. Shared temporary directory cleanup hit busy filesystem entries. Separate scratch directories isolated the test groups. Checks covered the revised callers and simulated read delivery. Extended default deadlines now require their original frozen policy. An installed fork with an unbound blind proposer fails before dispatch.

## Skill and review prompt limits

The catalog shrank from 96,170 to 4,322 bytes. Removing history alone eliminated 2,302 of the original 2,620 lines. The 13 shared and 10 embedded Skill entry points total 59,795 bytes, including the optional security review. Shared Skills default to 2,500 bytes and embedded Skills to 4,000. Architecture review allows 3,500 bytes and test quality review allows 3,000. Compaction allows 1,800 bytes, development implementation 3,200, development review and template authoring 4,500, measurement review 3,500 and optimization execution 3,800. Pretraining review, posttraining review, optimization reporting and training flow mapping each allow 3,000 bytes.

With the same short task, the measurement reviewer compiled to 10,262 bytes on the loop and 13,443 on the blind fork. Both fit the 16,000-byte regression limit. Actual task inputs remain subject to the run grant.

All 680 cases in the final seven source suites passed across isolated groups and focused reruns. They covered one-byte overruns, missing nested guides and scripts with arguments, unbound blind proposers and missing timeout policies. Another 20 Job benchmark, console and timeout checks passed. Preset sync, both code maps, Ruff and changed-file Pyright passed. Live model quality and training performance remain unmeasured.

## Opt-in compaction

On a development or troubleshooting loop use `--leaf-skill root/develop=ergora-mr-compaction`. Add `--leaf-skill root/review=ergora-mr-compaction` for independent review. Freeze behavior and negative cases before deletion and rerun matched checks for each candidate. Line count alone cannot establish a defect.

`sync_presets.py --check` checks all Skills, files and pins. Use `--check --base REF` to compare against a specific commit. Source validation passed preset sync, static checks, 70 preset tests and ten focused checks. The duplicate paragraph fixture initially exceeded the byte limit. Shortening the fixture isolated the intended failure. Model behavior remains unmeasured.

## Engineering review

The integrated Linux source run passed 922 tests across governance, presets, packets, Task MCP, projections, Autopilot, handoff and fallback provenance. Focused follow-ups rejected incompatible blind grants and verified that scoped packet paths respect exclusions. See [offline checks and navigation](../review/materials.md) and [re-review](../review/invoke-and-aggregate.md).

Autopilot now supports cross-run engineering review, indexed patches and optional reads of the three frozen source views.

The four core Skills lead with invariants and retain concrete examples. Architecture checks canonical ownership and compatibility paths. Test review requires a surviving oracle before pruning coverage. The offline preflight suite passed 857 Linux source cases. Local CLI runs exercised three successive candidates, a disputed objection and independent verification. Matched Python, Rust and C++/CUDA model trials remain pending.

Engineering review can freeze offline preflight evidence and recommend an optional security Skill.

The importer accepts existing SARIF 2.1.0 and check JSON. Only explicit Skill selection changes a leaf grant. Linux source checks exercised the combined byte ceiling, stale and edited reports, and all four dispatched prompts. The finding contract passed 854 selected tests including corrected fixture reruns. No external scanner ran.

Engineering review requires a concrete trigger for each P0/P1. A malformed response or contradictory approval prevents acceptance.

Source checks exercised trigger validation, distinct counterexamples, sibling retention and replay. Original decisions remain visible. Live reviewer precision is unmeasured.

The CLI groups nearby positive lines for display within two lines of the first finding. Exact JSON results remain unchanged. The template author uses Codex Astra high and captures one full verification pass per unchanged commit and test environment. The independent auditor uses Gemini Neon xhigh. Linux source checks passed 34 focused tests and 44 governance tests, then nine preset checks after restoring explicit SIGPIPE guidance, preset synchronization, both code maps, Ruff and changed-file Pyright. Live model behavior remains unmeasured.

[Autopilot](../operations/autopilot.md#route-and-recover-review-leaves) freezes the verification scope separately from the file list. The four required reviewers return JSON findings. The CLI warns about malformed results and combines exact matches for display while preserving each verdict.

Reordering the definition alone left the second dispatch unchanged because compilation sorted peers by ID. The preset now requests declaration order. With two slots, the dispatch log showed architecture and correctness first. The control workflow retained ID order. All 24 focused review tests and 145 workflow definition tests passed on Linux. Live provider cache hits and model behavior remain unmeasured.

The `ergora-orthogonal-review@1.0.14` refinement (`ergora-test-quality-reviewer@1.0.6`, aligned pretraining/posttraining review Skills, and `autopilot_cli` finding-path validation) compacts `instructions.md` to 3,698 bytes, records unverified upstream PR-description or requirements test/CI prose under `limitations` in `static-only` while keeping `verified-ci` and candidate-diff/in-run-handoff green claims blocking, specifies canonical repository-relative `findings[].file` paths (reserving attachment basenames or `""` at line `0` for non-repo packet items and flagging opaque `operator-evidence/...` URIs), and passed preset sync, Ruff, Pyright, 151 preset/governance/projection tests, 32 targeted autopilot review tests, and isolated adversarial defect-vs-clean checks on Linux. Live model rerun behavior on external PRs remains unmeasured.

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

Install `dev-loop` with `ergora workflow install-preset dev-loop`. Grant a clean git workspace (`--workspace-dir`), supply the task, and run the closed loop (`ergora-dev-loop`, `revise_from: root/develop`, `workspace-loop` runtime defaults, 262,144-byte material budget). The workspace implementer (`ergora-dev-implementer`, `codex` `gpt-6.3-astra` `high`, `workspace-task-mcp`, attaching the shared `ergora-dev-refactor` Skill plus its embedded `ergora-dev-implementer` Skill) dynamically plans from live callers, implements one minimal single-source slice with RED->GREEN tests (or honors an explicit diagnosis-only / no-change task), commits cleanly, and writes post-commit HEAD-stamped verification logs into `$ERGORA_ROUND_EVIDENCE_DIR`. The required read-only reviewer (`ergora-dev-reviewer`, `gemini-4-neon-xhigh`, `task-mcp`) verifies host-captured `workspace/ws-*.md` and the automatic `repo/` snapshot at `round_end_head` (including untouched-file peer `grep`, HEAD-stamp parity, failure-path/rollback checks, and clean git status) before returning `result.decision` (`approve` or `request-changes`).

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
