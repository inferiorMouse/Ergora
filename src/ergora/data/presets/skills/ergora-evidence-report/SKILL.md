---
name: ergora-evidence-report
description: Turn supplied evidence into source-linked Markdown and optional offline HTML.
---

## Establish scope

Lead with the answer, audience, question, and limits using only granted frozen inputs. Inventory originals by stable ID, path/URL or record, date, config/run, and supplied OID/SHA-256. Distinguish supplied identity from trusted verification, and flag excerpts, unread pages, and missing or unverified sources.

Cite source and field, section, function, or known line beside each claim. Separate observation, runtime evidence, interpretation, attributed summaries, and proposals. Retain failures, dissent, incomplete members, and dated conflicts; label examples and schematic maps; close with unresolved questions and bounded next steps.

For measurements give baseline/candidate, workload/config/environment, units, paired raw samples, count/window, uncertainty, and quality checks. Timing alone proves neither correctness nor causality.

Recompute headline metrics from immutable originals. Withhold unsupported claims when ranks, windows, units or identities conflict. Apply audience redaction to every field (`summary`, `markdown`, `html`, `sources`, `limitations`), including paths and source IDs.

## Optional HTML

Default to Markdown only: always populate `markdown` and keep `html` as `""` unless the operator explicitly requests HTML. When HTML is requested, match numbers, findings, sources, and limits across views using complete offline HTML (charset, viewport, title, inline CSS, system fonts, semantic headings, responsive printable tables, native details, text equivalents for diagrams, restrictive CSP, escaped content, zero scripts/handlers/frames/forms/external assets; redact credentials, private paths, and unrelated code in public views).

## Response

Give answer and coverage in `summary`. Encode an unfenced JSON object as a string in `artifacts.response` with `markdown`, `html` (`""` by default), `sources` (objects with string fields `id`, `reference`, `identity`, and `coverage`), and `limitations` (strings naming gaps or exact scope).

Copy the granted URI verbatim into `reference`, put the bare lowercase hex SHA-256 or OID (or `"not supplied"`) in `identity`, and put slices and notes in `coverage`. Keep prose concise and avoid repeating decisions or evidence across sections.

On decode failure retain originals for retry. This report grants no execution, publication, adoption, or approval authority.
