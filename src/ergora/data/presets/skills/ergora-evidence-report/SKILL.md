---
name: ergora-evidence-report
description: Turn supplied evidence into source-linked Markdown, structured KPIs/charts, and host-rendered offline HTML.
---

## Establish scope

Lead with the answer, audience, question, and limits using only granted frozen inputs. Inventory originals by stable ID, path/URL or record, date, config/run, and supplied OID/SHA-256. Distinguish supplied identity from trusted verification, and flag excerpts, unread pages, and missing or unverified sources.

In Task MCP, use `read` on ordinary text and Markdown attachments by their listed URI. Use `query` only for a listed `external_artifact` with a compatible target for `sqlite_ro` or `structured_filter`.

Cite source and field, section, function, or known line beside each claim. Separate observation, runtime evidence, interpretation, attributed summaries, and proposals. Retain failures, dissent, incomplete members, and dated conflicts; label examples and schematic maps; close with unresolved questions and bounded next steps.

For measurements give baseline/candidate, workload/config/environment, units, paired raw samples, count/window, uncertainty, and quality checks. Timing alone proves neither correctness nor causality.

Recompute headline metrics from immutable originals. Withhold unsupported claims when ranks, windows, units or identities conflict. Apply audience redaction to every field (`summary`, `markdown`, `html`, `kpis`, `charts`, `sources`, `limitations`), including paths and source IDs.

## Host-rendered HTML and structured visuals

Do not hand-write duplicate HTML. Leave `html` as `""` (or omit `html`). The host deterministically renders the complete, spacious, strict-CSP offline HTML page—including dynamic title, clickable table of contents, aligned tables, KPI cards, inline vector SVG charts, and Sources/Limitations appendices—directly from `markdown` plus optional `kpis` and `charts`.

Keep prose scannable and low-density: prefer short paragraphs, clean Markdown tables with `---:` right-aligned numeric columns (splitting overly wide tables when that aids reading), and concise bullet lists.

When quantitative evidence supports visual summaries, include optional `kpis` and `charts` fields whose numbers match `markdown` verbatim:

- `kpis` (optional array, max 16 items; prefer 3-4 executive cards): objects with required `label` and `value` strings, plus optional `delta` string and `tone` (`"neutral"`, `"positive"`, `"warning"`, or `"negative"`).
- `charts` (optional array, max 12 charts, max 32 items each): objects with required `kind` (`"bar"`, `"comparison"`, `"stacked_bar"`, or `"line"`), `title` string, optional `subtitle`, `unit`, `primary_label`, `secondary_label` strings, and non-empty `items` array of `{label, value, secondary_value?, note?, tone?}` where numeric values are finite numbers. For `stacked_bar`, item values must be non-negative with a positive sum (rendered as a 100% timeline bar plus legend). For `comparison`, either pair `value` (baseline) with `secondary_value` (candidate) or provide labeled single-value bars. For `line`, provide ordered progression points.

Example structured visuals:

```json
"kpis": [
  {"label": "Step Time", "value": "142.5 ms", "delta": "-24.3% vs baseline", "tone": "positive"},
  {"label": "Peak Memory", "value": "68.2 GiB", "delta": "-4.1 GiB", "tone": "positive"}
],
"charts": [
  {
    "kind": "stacked_bar",
    "title": "Single-Step Timeline Share",
    "unit": "ms",
    "items": [
      {"label": "GPU Compute", "value": 98.4, "tone": "positive"},
      {"label": "Exposed Comm", "value": 29.6, "tone": "warning"},
      {"label": "Host / Dataloader", "value": 14.5, "tone": "negative"}
    ]
  },
  {
    "kind": "comparison",
    "title": "Matched Baseline vs Candidate",
    "unit": "ms",
    "primary_label": "Baseline",
    "secondary_label": "Candidate",
    "items": [
      {"label": "Forward", "value": 64.0, "secondary_value": 49.2, "tone": "positive"},
      {"label": "Backward", "value": 108.5, "secondary_value": 81.1, "tone": "positive"}
    ]
  }
]
```

## Response

Give answer and coverage in `summary`. Encode an unfenced JSON object as a string in `artifacts.response` with required fields `markdown`, `sources` (objects with string fields `id`, `reference`, `identity`, and `coverage`), and `limitations` (strings naming gaps or exact scope), plus optional `html` (keep as `""`), `kpis`, and `charts`.

Serialize the report as JSON, then JSON-encode that string for `artifacts.response`. In every string, including Markdown, escape newlines as `\n`, quotes as `\"`, backslashes as `\\` and other control characters with JSON escapes. For example, the inner field `"markdown":"# Results\nSee \"A\""` becomes `\"markdown\":\"# Results\\nSee \\\"A\\\"\"` inside the outer string.

Copy the granted URI verbatim into `reference`, put the bare lowercase hex SHA-256 or OID (or `"not supplied"`) in `identity`, and put slices and notes in `coverage`. Keep prose concise and avoid repeating decisions or evidence across sections.

On decode failure retain originals for retry. This report grants no execution, publication, adoption, or approval authority.
