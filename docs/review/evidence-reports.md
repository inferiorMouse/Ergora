# Write reports from original evidence

English · [简体中文](../zh-CN/review/evidence-reports.md) · [Documentation](../README.md)

The `evidence-report` preset provides the read-only author `ergora-evidence-report-author@1.0.9`, workflow root `ergora-evidence-report@1.0.10`, and standalone leaf `root/author`. It organizes complete engineering, research or experiment material supplied by the operator into concise Markdown and, on explicit request, static self-contained HTML, with sources, actual coverage and unverified scope. Unlike the programmatic [`review report`](materials.md), which reads original reviewer runs without an LLM call, this leaf is an explicit report-author invocation. It does not issue formal approval.

## Optimization reports

Attach the [optimization report Skill](../../src/ergora/data/presets/skills/ergora-optimization-report/SKILL.md) to the evidence author. It includes a [layout](../../src/ergora/data/presets/skills/ergora-optimization-report/references/optimization-report-template.md).

Supply the complete original task, algorithm/computation/data-flow analysis (for example, the original `ergora-training-flow-map` result), redundancy evidence, baseline and every retained trial's full configuration, actual output locations, raw measurements and quality checks. The report proceeds from scope/objective to source flow and redundancy hypotheses, then comparable baseline/candidate tables, diagnosis, decisions and remaining bottlenecks. It preserves complete combined settings, negative results, missing evidence and measured/estimated/unverified distinctions. Different phases, hardware or useful work use separate tables; MFU is optional. This author does not run the flow-map predecessor or measure performance.

```bash
ergora workflow autopilot start report.yaml --leaf-skill root/author=ergora-optimization-report
```

Use `workflow: evidence-report` in `report.yaml`. The standalone commands below cover the base author.

## Prepare original material

Read the original evidence before writing the report. Keep the full input, prompt and result from the [leaf receipt](../definitions/workflows/leaf-calls.md), the review coverage, selected handoff material and original benchmark Job receipts. Document gaps where only excerpts are available.

In a UTF-8 `report-task.md`, state the audience, question, report scope, source identities/times, and full text or explicitly selected excerpts. For each source, provide its path/URL/original run ID, verified SHA256/Git OID and who checked the original bytes. When only an identity string is supplied, the author must mark it as operator-provided; the string cannot prove its own match. Include missing attachments, failed attempts, minority objections, incomplete members and unrun checks. Performance/quality claims also require the real baseline/candidate, fixed workload/configuration/environment, original data, units, samples/windows and independent correctness/quality coverage.

You can end the task with:

```text
Write an evidence report for maintainers from this material. Answer the question first,
reference source IDs for each claim, and distinguish original records, inferences,
recommendations and unverified scope. Preserve failures, objections and missing coverage.
Return both Markdown and complete static HTML. Without measurement data, use an
explanatory diagram or table. Use only the material actually supplied below;
do not invent unread sources or measured numbers.
```

For public output, prepare shareable source content and logical identifiers first; private originals retain their access boundaries. This read-only leaf does not automatically read a repository, fetch websites, execute a parser/profiler or run workflow predecessors.

## Pin the definition and invoke explicitly

Reuse the [complete manifest and single-leaf input](../definitions/workflows/leaf-calls.md#prepare-complete-single-leaf-input). [Register the project](../projects/registration.md) and authenticate the actual backend first. Importing definitions publishes only to the local definition library; it does not install a CLI, change project bindings or grant execution permission.

```bash
ergora workflow install-preset evidence-report
ergora workflow show ergora-evidence-report 1.0.10 --material
```

Save `report-grant.json` with the new root's exact read-only ceiling:

```json
{
  "schema_version": 1,
  "permissions": {"read": ["workspace", "definitions"], "write": [], "shell": false, "network": []},
  "limits": {"depth": 4, "instances": 8, "concurrency": 1, "material_bytes": 262144}
}
```

```bash
ergora workflow prepare-manifest ergora-evidence-report 1.0.10 \
  --grant ./report-grant.json --directory ./report-manifest
ergora workflow prepare-from-manifest ./report-manifest root/author \
  --task ./report-task.md --directory ./report-input --max-prompt-bytes 190000
ergora workflow verify-input ./report-input --material
ergora workflow check-input my-project ./report-input --mode text-only
ergora workflow run-input my-project ./report-input --mode text-only --timeout 300
ergora run graph leaf my-project RUN_ID > ./report-observation.json
```

The full Skill is self-contained and can be inlined in text-only mode, without MCP attachments or new tool grants. `max-prompt-bytes` limits the complete UTF-8 prompt; it does not promise model capacity. The bundled author defaults to `antigravity-cli` `gemini-4-neon-xhigh` with `effort: "xhigh"` (Linux or WSL2). The `root/author` role is `inspector` and its minimum effort is `xhigh`. Keep the declared minimum, or pass `--allow-provider-switch` with an explicit model, mapped effort floor, and `--backend-reason` when switching providers (including native Windows). Supply the operator's existing provider configuration through `--codex-config` when switching to a custom Codex provider; templates store no provider credentials. Checking admission does not call the model or establish installation/authentication. Standalone `workflow run-input` does not automatically retry or switch providers. Retain failed/unknown/timed-out original runs and reconcile through their original owner.

## Inspect the original result and export reading views

Inspect `run.status` plus `input.available`, `prompt.available` and `result.available` in the observation. CLI exit 0 alone does not establish report success. The complete original result stays in `result.document`, with the existing `summary` and `artifacts.response` envelope. The response is a JSON string specified by the authoring prompt:

|Field|Author output|
|---|---|
|`markdown`|Complete Markdown report with sources and limits|
|`html`|Empty string by default. When explicitly requested, complete static HTML with matching conclusions, numbers, sources and limits|
|`sources`|Array of objects with string fields `id/reference/identity/coverage`, recording actual reading and identity-verification coverage|
|`limitations`|String array of missing, unread, unverified or inapplicable scope|

Standalone `workflow run-input` and Autopilot both enforce `evidence-report-v1` on the host before recording success. Autopilot repeats the check on replay. The contract also applies to authors in nested report workflows. Rejection records `invalid_evidence_report` and preserves the original provider result and telemetry.

Autopilot retries a read-only report or trial reviewer once per leaf per round by default for malformed JSON or response shape errors. Set `budget.max_retries` to a nonnegative integer, or zero to disable these retries. A retry uses the original deadline and remaining wall budget. The new attempt receives the failed attempt ID and a field or parse location. The rejected response stays in its original record and never becomes an accepted result.

The host recomputes `evidentiary_status` at invocation, receipt inspection and cold replay. Look in the original leaf observation’s `run` and `result` or in the corresponding Autopilot `acceptance_report.leaf_results` row. A nonempty list earns `verified_refs` only if every reference resolves to one authorized frozen original and every supplied identity matches. Use a scoped URI, stable alias, SHA-256 or granted `<commit>:path`. For an inline selection such as `README.md#L2-L4`, the digest covers the supplied excerpt. The host never follows live links or mutable HEAD.

Empty, ambiguous, mismatched or mixed lists yield `unverified`. Inspect `resolved_sources` and `unresolved_sources` by zero-based index and failure reason, without disclosing input names. A structurally valid report stays available without automatic retries. Resolution alone establishes neither reading coverage nor accuracy or authority to act.

The inner JSON must contain exactly the four fields above without code fences. Nonempty HTML requires a complete document with charset, viewport and an offline content security policy such as `default-src 'none'; style-src 'unsafe-inline'; img-src data:`. Assets must use same-document fragments or permitted inline bitmap and font data. Scripts, event handlers, forms, frames, relative assets and external loads are forbidden. Citations may use ordinary HTTP, HTTPS and fragment links.

The host checks the summary and every report field for recognizable credentials. Public and external reports must also omit private local paths. Specify `audience: public` or `audience: internal` in the task. Structured audience parameters take precedence. Unspecified reports default to internal use.

In both modes, verify facts, agreement between views and browser rendering. Preserve the original observation and machine-readable material. Export the reading views into a new directory.

```bash
python - ./report-observation.json ./report-views <<'PY'
import json
from pathlib import Path
import sys

observation = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
if observation["run"]["status"] != "succeeded" or not all(
        observation[name]["available"] for name in ("input", "prompt", "result")):
    raise SystemExit("Original report run or material is incomplete; retain and inspect it")
response = observation["result"]["document"]["artifacts"]["response"]
report = json.loads(response)
destination = Path(sys.argv[2])
destination.mkdir()
(destination / "report.json").write_bytes(response.encode("utf-8"))
(destination / "report.md").write_bytes(report["markdown"].encode("utf-8"))
if report["html"]:
    (destination / "report.html").write_bytes(report["html"].encode("utf-8"))
PY
```

Export decodes the original model string without overwriting originals or manually rewriting HTML as purported Agent output. Before opening HTML, check that source text/excerpts are escaped, with no scripts, event handlers, remote styles/images/fonts, iframes or forms. A complete self-contained page should include a restrictive meta CSP. Markdown, source tables and HTML must agree on conclusions, failures and limits; quantitative charts must cite real original data. If output is unsuitable, retain the first result and explicitly make another call into a new version. Export is not an automatic approval/retry mechanism.

HTML navigation, tables, inline SVG and native disclosure elements are reading aids. The page has no execution, approval, adoption or release status. Record static checks, model recommendations and actual evidence acceptance separately. External publication, training, candidate adoption and human release use their existing authorization and owners.

The bundled [report Skill](../../src/ergora/data/presets/skills/ergora-evidence-report/SKILL.md) defines the author's method and output obligations.

[Candidate handoff evidence](../development/evidence-and-export.md) · [Benchmark Jobs](../operations/autopilot.md)
