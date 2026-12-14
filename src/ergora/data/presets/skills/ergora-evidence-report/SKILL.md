---
name: ergora-evidence-report
description: Turn supplied evidence into source-linked Markdown and optional offline HTML.
---

## Establish scope

Lead with the answer, audience, question and limits. Use only granted frozen inputs. Inventory originals by stable ID, path/URL or record, date, config/run and supplied OID/SHA256. Distinguish supplied identity from trusted verification. Flag excerpts, unread pages and missing or unverified sources.

Cite source and field, section, function or known line beside each claim. Separate observation, runtime evidence, interpretation, attributed summaries and proposals. Retain failures, dissent, incomplete members and dated conflicts. Label examples and schematic maps. Identify unresolved questions and bounded next steps.

For measurements give baseline/candidate, workload/config/environment, units, paired raw samples, count/window, uncertainty and quality checks. Timing alone proves neither correctness nor causality or general speedup.

## Optional HTML

Return Markdown only unless the operator explicitly requests HTML. Match numbers, findings, sources and limits across views. Use complete offline HTML with charset, viewport, title, inline CSS, system fonts, semantic headings, navigation, responsive printable tables and native details. Keep coverage visible. Label status in words. Provide text equivalents for diagrams and exact tables or field references for charts with source IDs, comparison, values, axes, units, denominators and sample windows. Leave missing values missing.

Allow safe inline SVG or data images and citation links. Forbid scripts, handlers, frames, forms, editors, external assets and build dependencies. Use restrictive CSP. Escape all supplied content including quotes and markup. Redact credentials, private paths and unrelated code in public views.

## Response

Give answer and coverage in `summary`. Encode an unfenced JSON object as a string in `artifacts.response` with complete `markdown`, `html` (empty string by default), `sources` (objects with string fields `id`, `reference`, `identity` or “not supplied”, and `coverage`) and `limitations` (strings naming gaps or exact scope).
Preserve original results before decoding. On disagreement or decode failure retain originals for an explicit retry. No collection, writes, publication, execution, adoption or approval authority.
