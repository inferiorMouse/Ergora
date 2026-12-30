# Structured KPIs and Charts Schema

When quantitative evidence supports visual summaries, include optional `kpis` and `charts` fields in the outer JSON payload alongside `markdown`. Every number in `kpis` and `charts` must match `markdown` and immutable originals verbatim.

## Field specification

- `kpis` (optional array, max 16 items; prefer 3-4 executive cards): objects with required `label` and `value` strings, plus optional `delta` string and `tone` (`"neutral"`, `"positive"`, `"warning"`, or `"negative"`).
- `charts` (optional array, max 12 charts, max 32 items each): objects with required `kind` (`"bar"`, `"comparison"`, `"stacked_bar"`, or `"line"`), `title` string, optional `subtitle`, `unit`, `primary_label`, `secondary_label` strings, and non-empty `items` array of `{label, value, secondary_value?, note?, tone?}` where numeric values are finite numbers.
  - `stacked_bar`: item values must be non-negative with a positive sum (rendered as a 100% timeline bar plus legend).
  - `comparison`: pair `value` (baseline) with `secondary_value` (candidate), or supply labeled single-value bars.
  - `line`: supply ordered progression points.

## Example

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
