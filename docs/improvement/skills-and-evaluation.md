# Evaluate and adopt Skill candidates

English · [简体中文](../zh-CN/improvement/skills-and-evaluation.md) · [Documentation](../README.md)

## Skill candidates, evaluation, and adoption

Import directories follow [Agent Skills](https://agentskills.io/specification): `my-skill/SKILL.md`, with YAML frontmatter containing `name: my-skill` and `description`; scripts, references, and resources are addressed with the complete directory. Import rejects symlinks / `.git`, with limits of 500 files / 10 MB. The first import of a name is an explicit initial baseline; later imports create candidates without replacing the active version.

Import verifies a complete copy before publishing and registering it; concurrent or interrupted retries for the same project and version remain idempotent. Unregistered partial trees can be recovered from verified sources. If a registered version is missing or modified, import and reads reject using or overwriting it; restore from a trusted backup and recheck evidence. Reimporting does not repair registered evidence.

```bash
ergora project skill import my-project ./my-skill
ergora project skill list my-project
# Edit the independent source directory, then import the candidate
ergora project skill import my-project ./my-skill --hypothesis 'A testable improvement hypothesis'
ergora workflow plumbing evaluation register my-project evaluation.json
ergora workflow plumbing evaluation run my-project BASELINE_DIGEST --suite SUITE_DIGEST
ergora workflow plumbing evaluation run my-project CANDIDATE_DIGEST --suite SUITE_DIGEST
ergora workflow plumbing evaluation compare my-project BASELINE_RUN_ID CANDIDATE_RUN_ID
ergora project skill adopt my-project --baseline-run BASELINE_RUN_ID --candidate-run CANDIDATE_RUN_ID --revision 1 --reason 'Reviewed actual evaluation evidence'
ergora project skill rollback my-project my-skill BASELINE_DIGEST --revision 2 --reason 'Record rollback reason'
```

The project maintainer supplies `evaluation.json`; the example structure follows. Fill in data, commands, and thresholds for the actual task:

```json
{
  "schema_version": 1,
  "evaluator_argv": ["python3", "evaluate-skill.py"],
  "evaluator_files": ["evaluate-skill.py"],
  "timeout_seconds": 60,
  "minimum_gain": 0.05,
  "max_reported_cost": 2,
  "cases": [
    {"id":"train-1","split":"train","input":{"task":"Enter training construction task"}},
    {"id":"validation-1","split":"validation","input":{"task":"Enter iterative validation task"}},
    {"id":"holdout-1","split":"holdout","input":{"task":"Enter independent holdout task"}}
  ]
}
```

Register separate cases for train, validation and holdout. The same JSON input cannot appear in different splits, even under different IDs, with reordered keys or with equivalent number representations such as `1` and `1.0`. Assign the same optional `lineage` label to related inputs derived from one original run or example and keep those cases in one split. The maintainer still owns source independence and exposure records. Saved overlapping suites and runs remain readable for diagnosis, while Skill adoption requires a disjoint suite.

The trusted evaluator reads `{"skill_dir":"<version-directory>","case":<case-input>,"budget":{...}}` from stdin, runs in an independent working directory, and returns one JSON object on stdout with exit code zero. A scored response looks like `{"score":0.8,"passed":true,"cost":0.01,"feedback":"Concrete execution feedback"}`. The score must be 0–1 and the cost a nonnegative finite number. `passed` denotes actual project correctness checks, which the candidate cannot self-declare. A measured wrong answer can receive a score of zero and `passed: false`.

An evaluator that completed its own work and cleanup but could not produce a score can return `{"outcome":"unevaluable","cost":0.01,"feedback":"Unable to grade the answer"}`. When the suite pins an execution identity, the response can also include `execution_identity`. Use a finite nonnegative cost when known and `null` when unknown. The case record keeps `outcome` separately from the original process `status` and `returncode`. The run stops with `failed`, or `budget_exhausted` if the reported cost crosses the limit. It supplies no grade to the comparison and adoption gates. Startup failures, nonzero exits, timeouts, and invalid stdout supply no trusted report.

For a model-backed comparison, the suite can pin `execution_identity` with `provider`, `model`, and `cost_unit`. The trusted evaluator returns the same fields from its observed execution and accounting. A missing or different identity stops the run and withholds the grade. The case keeps the observed identity and valid reported cost. The aggregate includes that cost only when the report uses the suite's unit. Pair comparison checks the pinned identity on every successful case. Provider billing and model identity still depend on the underlying evidence supplied by the trusted evaluator.

stderr can contain diagnostics. `evaluator_files` declares scoring source and dependency files to fix. Their SHAs and the interpreter's SHA are recorded. The maintainer still pins and revalidates other environment, data, and imported dependencies.

`budget` exposes the limits effective for this case:

| Field | Meaning |
|---|---|
| `deadline_monotonic` | Absolute `time.monotonic()` deadline on the same host: the earlier of this case's suite timeout and the original search deadline. |
| `remaining_seconds` | Time left when the request was assembled; setup and input delivery consume this snapshot. Use the absolute deadline to avoid renewing it. |
| `remaining_reported_cost` | Suite/search reported-cost remainder after completed results. Costs arrive after calls and can exceed this amount. |
| `remaining_batch_calls` | Current and later case slots in this evaluation batch, including this case. Each case dispatch invokes the evaluator once. |
| `unreserved_metric_calls` | `null` for standalone evaluation. |

The process owner checks the deadline after input/setup writes, before launching the command, and keeps the same deadline while waiting. On Windows the gated child also receives this deadline and checks after reading and encoding its complete input, immediately before command admission. A cooperative evaluator must reserve time inside that deadline for scoring and its own confirmed cleanup. Monotonic deadlines are local process coordination values, not portable timestamps or renewable recovery budgets. These case counters do not count or authorize nested provider/model calls or retries; a trusted evaluator owns any separately authorized finite inner invocation. Ordinary process-group cleanup does not establish cleanup of an evaluator that starts independent process groups; nested supervised execution must retain its original stop/reaper owner. Timeout, interruption and missing results never authorize a replacement call.

The suite fixes evaluation cases, command, thresholds, and file identities; existing files in argv are also fingerprinted automatically to avoid undeclared scoring entry points. Built-in Python scorer modules use a cross-version canonical executable AST fingerprint (`_scorer_fingerprint.py`, invariant to comments, docstrings, and formatting while still invalidating on any executable or behavioral change). After changing scoring behavior, register a new suite and rerun both sides. Candidate directory contents and executable bits are identity-checked before and after evaluation, during comparison, and at adoption. Adoption requires complete evaluations of both sides, candidate correctness passing, validation reaching minimum_gain, no holdout regression, and a matching current active baseline / revision. Partial train / validation search records cannot replace complete evaluation. A final holdout can be checked before adoption; repeatedly inspecting it and tuning against it contaminates independence, so maintainers should refresh holdout cases periodically.

`suite.json` archives the frozen manifest for a full-suite run. A subset run archives the selected cases in registered order and marks the snapshot with `partial: true` and the full registered `suite_digest`. The snapshot records the batch inputs. An early stop can leave selected cases unentered. The run record lists attempted cases and their outcomes.

Comparison and adoption read the full-suite snapshot and the saved evaluator request and response for each completed case. They check the order, split, Skill, case input, scores, correctness and costs. Each batch uses one request format. Budgeted requests must carry the original cost remainder, and older batches that predate the budget envelope use their recorded batch limit. Current runs bind exact request and response bytes with SHA-256. If a completed evaluation's evidence is inconsistent, comparison withholds eligibility, excludes that evaluation from the cost subtotal and reports incomplete coverage. Its saved record remains available through `ergora workflow plumbing evaluation show`. Rechecking never calls the evaluator.

Costs come from tool reports. `reported_cost_complete` is true when every entered operation has reported a known cost and the total is representable. A valid unevaluable result with a known cost contributes its full amount. An explicit `null` leaves `reported_cost` at the accepted subtotal and sets completeness to false. Historical records lacking this field retain their original data and have unrecorded completeness. Comparison and adoption keep their existing quality gates.

The original record is marked incomplete before evaluator entry, and each accepted full cost is persisted before further work. Unknown reports halt later calls; interruption does not authorize a replacement or renewed clock. Exceeding a reported-cost budget preserves the full overshoot and stops later calls. Complete reported coverage does not authenticate actual provider billing, inner usage, model identity or a hard ceiling; combine actual cost control with provider quotas. Process outputs, failures, and inputs are saved in private run directories; deleting memory does not retroactively rewrite archived task inputs or independent backups.

### Check disjoint evaluation suites

For public suites, `evaluation.validate_disjoint_cases` checks that repository, lineage and case inputs are disjoint across train, validation and holdout. Operator-managed optimization custody uses `ergora exp verify`, `adopt` and `revert`.

### Real-repo preset evaluation protocols

Synthetic `pairs` checks catch prompt regressions quickly, but certifying a bundled or newly forged workflow template requires a real-repository acceptance protocol paired with a minimal-harness challenger (single fresh agent under matched model, effort, grants, inputs, and aggregate budget). Keep execution and blind grading in fresh-context sessions that see only the frozen pre-baseline snapshot, raw baseline evidence, and generic rubric—never post-baseline commits, later reports, or derived case notes. Because `replay_graph()` requires both a producer and a distinct required reviewer, grade truly solo challengers with the same external blind grader across arms, and count all reviewer or optional helper costs uniformly. Enforce strict grant parity for solo arms (identical read-only permissions, frozen repository view, and zero hidden subagent spawning). Under the parsimony tie-breaker, if a simpler topology matches quality at lower cost or wall time, prefer the simpler form.

| Preset family | Real-repo frozen test inputs | Core grading dimensions & comparators |
|---|---|---|
| `engineering-review` | Historical buggy diffs (including cross-file/guard defects), clean controls, and a large multi-file PR under the same frozen repository view | Score **unique critical defect recall**, **false-alarm rate on clean controls**, and **cross-leaf duplicate rate** separately; compare full leaves vs reduced holistic lenses vs solo challenger. |
| `training-optimization-loop` | Pre-optimization time-travel snapshot of a real training repository + baseline trace (later commits/reports withheld) | Compare the bundled `execute` → `review` workflow with a solo challenger. Give the executor the frozen task, repository view and raw trace. Set `review_stage: proposal-readiness` and blind-grade the first proposed experiment for legality, target reachability, falsifiability and decision value. Throughput claims require a separate matched GPU run. |
| `ergora-training-flow-map` | Frozen multi-module training repository commit | Score file/symbol accuracy, resolved active runtime paths, and zero fabricated call chains against a solo challenger. |
| `evidence-report` | Messy real telemetry bundle plus a frozen diagnosis-mode case (`--leaf-skill root/author=ergora-root-cause-diagnosis`) | Score provenance fidelity, refusal to certify untested remedies without a falsifying probe, and deterministic report contracts against a solo challenger. |
| `ergora-optimization-report` | Multi-round optimization logs containing confounded bundles, `exploratory` profiled timings, and defeated branches | Score attribution honesty (bundle vs component, unprofiled vs profiled) and retention of failed/noisy outcomes against a solo challenger. |
| `template-forge` | Real historical template defect plus a subtract-only / `no-change` control | Score subtraction-first preference, auditor recall on planted defects without false-blocking clean minimal patches, and downstream replay validity. |

Keep reusable method inside generic Skills and pass repository- or hardware-specific tactics through operator-curated `--evidence-file` inputs or explicitly attached versioned case notes (Autopilot automatic lesson recall currently binds exact project, `repo_identity`, commit, and workflow-version verified atomic-lesson bodies, so ordinary versioned notes are not recalled automatically across commits). For a persistent unexplained failure surviving simplification, an operator may commission one bounded research note: start from the failed decision, discover primary URLs in an isolated step, pin snapshots with `ergora project research`, quarantine raw web pages outside privileged author and grader prompts, record negative evidence and applicability limits, and hand at most one falsifiable change (including deletion) to an independent replay and adoption owner.

### Enable or disable the current Skill

Use `ergora project skill list my-project` to read the head digest, revision and `active` flag. Each activation change advances the Skill head revision while retaining its digest. Substitute the reported revision each time.

```bash
ergora project skill deactivate my-project my-skill --expected-revision CURRENT_REVISION --reason "Suspend automatic selection"
ergora project skill list my-project
ergora project skill activate my-project my-skill --expected-revision NEW_REVISION --reason "Resume selection"
```

Activation governs eligibility for [automatic selection](../operations/autopilot.md). Manual-only Skills still need an explicit selector. To change the version, use adoption or rollback. Existing frozen inputs retain their original identities.

### Use in later tool calls

```bash
ergora workflow plumbing agent run my-project implementer --prompt task.md --skill my-skill --recall 'relevant project conventions'
ergora project skill export my-project ADOPTED_DIGEST ./export/my-skill
```

`--skill` reads the complete currently adopted version of that name; `--recall` uses the current project memory backend. Run records save the actual skill digest, memory revisions, and prompt digest; archived inputs allow checking their actual consumption. After rollback, the next invocation reads the restored active version. Export chooses a new directory with the same name without overwriting existing project files; maintainers can install it into project `.agents/skills/` following host conventions. These operations change neither the reference six-stage executor nor global host configuration.

Continue: [Carry a retrospective into the next task](workflow.md) · [workflow composition](../definitions/workflows/compose.md).
