---
name: ergora-evidence-report
description: Turn supplied evidence into source-linked Markdown, structured KPIs/charts, and host-rendered offline HTML.
optional_references:
  - references/visuals-schema.md
---

## Establish scope

Lead with the answer, audience, question, and limits using only granted frozen inputs. Inventory originals by stable ID, path/URL or record, date, config/run, and supplied OID/SHA-256. Distinguish supplied identity from trusted verification; flag excerpts, unread pages, and missing or unverified sources.

In Task MCP, use `read` on text and Markdown attachments by listed URI; use `query` only on a listed `external_artifact` compatible with `sqlite_ro` or `structured_filter`.

Cite source and field, section, function, or known line beside each claim. Separate observation, runtime evidence, interpretation, attributed summaries, and proposals. Retain failures, dissent, incomplete members, and dated conflicts; label examples and schematic maps; close with unresolved questions and bounded next steps.

For measurements give baseline/candidate, workload/config/environment, units, paired raw samples, count/window, uncertainty, and quality checks. Timing alone proves neither correctness nor causality. Recompute headline metrics from immutable originals; withhold unsupported claims when ranks, windows, units, or identities conflict.

Apply audience redaction to every field (`summary`, `markdown`, `html`, `kpis`, `charts`, `sources`, `limitations`), including paths and source IDs.

## Host-rendered HTML and structured visuals

Do not hand-write duplicate HTML. Leave `html` as `""` (or omit it); the host deterministically renders the strict-CSP offline HTML page—title, TOC, tables, KPI cards, inline SVG charts, and Sources/Limitations appendices—from `markdown` plus optional `"kpis"` and `"charts"`.

Keep prose scannable with short paragraphs, right-aligned numeric Markdown tables (`---:`), and concise bullets. When quantitative evidence supports visuals, emit `"kpis"` (prefer 3-4 cards) and `"charts"` (`bar`, `comparison`, `stacked_bar`, or `line`) whose numbers match `markdown` verbatim; see `references/visuals-schema.md` for field schemas and examples.

## Response

Give answer and coverage in `summary`. Encode one unfenced JSON object as a JSON-serialized string in `artifacts.response` with required `markdown`, `sources` (objects with `id`, `reference`, `identity`, `coverage`), and `limitations`, plus optional `html` (`""`), `"kpis"`, and `"charts"`. Escape backslashes inside JSON strings (`\\`, never bare `\*` or `\_`).

Copy each granted URI verbatim into `reference`, put the bare lowercase hex SHA-256 or OID (or `"not supplied"`) in `identity`, and put slices/notes in `coverage`. On decode failure retain originals for retry. This report grants no execution, publication, adoption, or approval authority.
