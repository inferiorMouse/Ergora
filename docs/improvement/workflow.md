# Carry a retrospective into the next task

English · [简体中文](../zh-CN/improvement/workflow.md) · [Documentation](../README.md)

Start with `ergora exp trajectories --project my-project` to find a completed run, including a success worth repeating. Compare `ergora exp telemetry` and `ergora exp audit` with its original receipts. To test whether a simpler workflow retains that result, [observe and replay](retrospectives.md#observe-a-completed-run-and-verify-a-proposed-workflow) under an explicit budget.

Ergora separates retrospective outputs into three independent candidates: project memory, a standard Skill, and a workflow version. You can adopt any one of them. Candidate generation, model review, and export do not adopt anything automatically; each output retains its own original record, and Development Tasks explicitly select and freeze them again.

Before starting, prepare the environment using [installation and configuration](../install/linux.md#choose-an-installation-profile), register your project, and configure the backend you will actually use. `my-project` in the commands is the project ID; relative file paths are relative to the directory running the CLI. Web paths refer to directories readable by the machine hosting the console.

```mermaid
flowchart TD
    A[Read complete evidence and negative results from the same task] --> B[Explicitly select sources and prepare frozen input]
    B --> C[Run author and review leaves; retain original replies]
    C --> D[Inspect and export selected candidates]
    D --> E[Skill: fix a trusted evaluation suite, evaluate both sides, explicitly adopt]
    D --> F[Memory: verify text, sources, and expiry; explicitly save]
    D --> G[Workflow: import a new version, preview permissions, save the exact manifest]
    E --> H[Explicitly select current materials for a new Development Task]
    F --> H
    G --> H
    H --> I[Prepare, preview, and create; freeze all ancestor materials]
    I --> J[Separately submit six-stage execution and approve its plan]
```

## Prepare and inspect candidates

First [collect and read the complete evidence](retrospectives.md#select-complete-offline-evidence-for-a-retrospective), retaining the original task, run, receipts, file digests, failures, and unknown costs. Authors and reviewers can use different backends; static graphs with dependency edges still require complete predecessor handoffs using the template's [single-leaf invocation steps](retrospectives.md#generate-a-provenance-bound-skill-retrospective-candidate). The graph itself does not mean those leaves have executed.

In the console's “Retrospective improvement”, select the project and candidate direction, prepare complete inputs, explicitly invoke the selected leaves, then inspect the original results and export. The CLI uses `ergora workflow plumbing retrospective prepare` / `prepare-memory` / `prepare-workflow`, with inspection and export commands for the same direction. The table below links complete fields and examples. Save the input digest, original result SHA256, candidate digest, and export directory returned each time; they identify this selection and do not certify quality.

|Candidate|Instructions|Original interface for explicit adoption|
|---|---|---|
|Skill|[Complete Skill candidate](retrospectives.md#generate-a-provenance-bound-skill-retrospective-candidate)|Import the directory; fix the same trusted suite; evaluate both sides and compare; `ergora project skill adopt`|
|Project memory|[Memory candidate](retrospectives.md#generate-a-provenance-bound-memory-retrospective-candidate)|Run `ergora project memory save` with the complete `memory.txt`, original sources, and original revision|
|Workflow|[Complete root candidate](retrospectives.md#generate-a-provenance-bound-workflow-retrospective-candidate)|`ergora workflow import` a new version; preview original permissions; explicitly freeze-manifest|

## Adopt each output separately

**Skill:** Importing a later version only adds a candidate; the active head stays unchanged. A maintainer registers the trusted suite in advance, fixing evaluator files and train / validation / holdout cases; the generator cannot change the evaluator or access hidden holdout cases. Evaluate the original baseline and candidate separately, inspect the complete comparison, then adopt with a reason. Use “Skill evolution” in the console. The core CLI steps follow; use the digests and run IDs actually returned by each command.

```bash
ergora project skill import my-project ./candidates/my-skill
ergora workflow plumbing evaluation register my-project ./trusted-suite.json
ergora workflow plumbing evaluation run my-project BASELINE_DIGEST --suite SUITE_DIGEST
ergora workflow plumbing evaluation run my-project CANDIDATE_DIGEST --suite SUITE_DIGEST
ergora workflow plumbing evaluation compare my-project BASELINE_RUN CANDIDATE_RUN
ergora project skill adopt my-project --baseline-run BASELINE_RUN --candidate-run CANDIDATE_RUN --revision CURRENT_HEAD_REVISION --reason 'Reviewed complete evaluation and applicability scope'
```

**Memory:** Explicitly add or correct an entry in “Long-term memory”, select the exported UTF-8 file, and verify the source, ID, expected revision, and expiry in `receipt.json` before saving. `save.memory_id` / `save.expected_revision` in the export receipt map to CLI `--id` / `--revision` and HTTP `id` / `revision`; the receipt is not an HTTP request that can be submitted unchanged. Omit the original ID for a new entry; corrections append to its original revision history without overwriting it. Omitting expiry when correcting preserves the original deadline; restoring expired material does not renew it automatically.

**Workflow:** Explicitly import the complete directory in “Agent and composition library”, close the receipt window, click “Refresh definition library”, select the exact ID / version in the receipt, then preview and save the complete manifest. Import checks dependencies and rejects missing child definitions; when sharing a single root directory, separately provide and import its exact dependencies. Importing a new version does not change an old manifest or select or run it automatically.

## Freeze the next input

Choose the approved resource versions when preparing a new workflow. Preview under the project's grant, freeze that preview and verify the resulting manifest. Recover earlier runs from their original manifests and receipts. [Composition guide](../definitions/workflows/compose.md)
