"""Tests for the evidence-report HTML/SVG renderer, structured schema, skills, and CLI ergonomics."""

from __future__ import annotations

import base64
import hashlib
import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from fixtures.autopilot_support import report_document, workspace_reply
from fixtures.git_support import init_git_repo
from fixtures.workflow_support import grant

from ergora.agents.backend_adapters.antigravity import AntigravityBackend
from ergora.autopilot.attempts import _agent_receipts
from ergora.autopilot.coordination import engine
from ergora.autopilot.policy import profiles
from ergora.configuration import projects
from ergora.definitions import _report_html, evidence_report, workflows
from ergora.identity import sha256_bytes
from ergora.interfaces import cli
from ergora.storage.state import State

_PRESETS_ROOT = Path(__file__).resolve().parents[1] / "src" / "ergora" / "data" / "presets"


def _doc_from_payload(payload: dict) -> dict:
    return {"artifacts": {"response": json.dumps(payload)}}


def _sample_kpis() -> list[dict]:
    return [
        {"label": "Step Time", "value": "142.5 ms", "delta": "-24.3% vs baseline", "tone": "positive"},
        {"label": "Throughput", "value": "48,200 tok/s", "delta": "+32.1%", "tone": "positive"},
        {"label": "Exposed Comm", "value": "18.2%", "delta": "warning", "tone": "warning"},
        {"label": "Host Stalls", "value": "4.1 ms", "delta": "+1.2 ms", "tone": "negative"},
    ]


def _sample_charts() -> list[dict]:
    return [
        {
            "kind": "stacked_bar",
            "title": "Single-Step Timeline Share",
            "subtitle": "Steady-state rank 0 average across 50 steps",
            "unit": "ms",
            "items": [
                {"label": "GPU Compute", "value": 98.4, "tone": "positive"},
                {"label": "Overlapped Comm", "value": 18.0},
                {"label": "Exposed Comm", "value": 20.1, "tone": "warning"},
                {"label": "Host / Dataloader", "value": 6.0, "tone": "negative", "note": "Spike on batch 14"},
                {"label": "Zero Bucket", "value": 0.0},
            ],
        },
        {
            "kind": "comparison",
            "title": "Matched Baseline vs Candidate",
            "unit": "ms",
            "primary_label": "Baseline",
            "secondary_label": "Candidate",
            "items": [
                {"label": "Forward", "value": 64.0, "secondary_value": 49.2, "tone": "positive"},
                {"label": "Backward", "value": 108.5, "secondary_value": 81.1, "tone": "positive"},
                {"label": "Optimizer", "value": 15.8, "secondary_value": 12.2, "tone": "neutral"},
            ],
        },
        {
            "kind": "bar",
            "title": "Top Operator Families",
            "unit": "ms",
            "items": [
                {"label": "GEMM / Linear", "value": 61.2, "tone": "neutral"},
                {"label": "Attention", "value": 28.4, "tone": "positive"},
                {"label": "AllReduce Delta", "value": -4.5, "tone": "warning", "note": "Negative delta supported"},
            ],
        },
        {
            "kind": "line",
            "title": "Milestone Step Time Progression",
            "unit": "ms",
            "primary_label": "Candidate",
            "secondary_label": "Target",
            "items": [
                {"label": "M0", "value": 188.3, "secondary_value": 150.0},
                {"label": "M1", "value": 169.0, "secondary_value": 150.0},
                {"label": "M2", "value": 154.2, "secondary_value": 150.0},
                {"label": "M3", "value": 142.5, "secondary_value": 150.0, "tone": "positive"},
            ],
        },
    ]


def test_markdown_to_html_renders_publication_grade_document_with_toc_kpis_svg_and_csp():
    from justhtml import JustHTML

    markdown = (
        "# Training Optimization Report: **7B Dense**\n\n"
        "Matched step time dropped from `188.3 ms` to **142.5 ms** with `all_reduce_ms` and "
        "max_batch_size preserved (no accidental italics on snake_case).\n\n"
        "## 1. Executive Summary\n\n"
        "> **Callout:** Paired trials passed numerical parity.\n\n"
        "- Item one with **bold `code_span`** and *italic* and ~~old~~\n"
        "  - Nested bullet\n"
        "- Item two\n\n"
        "1. First ordered\n"
        "2. Second ordered\n\n"
        "---\n\n"
        "## 2. Matched Trials\n\n"
        "| Trial | Rate (tok/s) | Step (ms) | Notes |\n"
        "| :--- | ---: | :---: | :--- |\n"
        "| Baseline | 36,480 | 188.3 | `a | b` escaped \\| pipe |\n"
        "| Candidate | 48,200 | 142.5 | Verified |\n\n"
        "```python\n"
        "x = '<script>alert(1)</script>'\n"
        "```\n"
    )
    source = {"id": "S1", "reference": "operator-evidence/0001", "identity": "a" * 64, "coverage": "Full trace"}
    payload = {
        "markdown": markdown,
        "sources": [source],
        "limitations": ["Exploratory rank 1 trace unread."],
        "kpis": _sample_kpis(),
        "charts": _sample_charts(),
    }
    # Omitting html field altogether is supported and host always generates report HTML.
    validated = evidence_report.validate_evidence_report_document(_doc_from_payload(payload))
    html = validated["html"]
    assert html.startswith("<!doctype html>") and html.endswith("</body></html>")

    page = JustHTML(html, sanitize=False)
    title_el, = page.query("head > title")
    assert title_el.to_text() == "Training Optimization Report: 7B Dense"

    # Strict static CSP matches exact sha256 of <style> and zero scripts/inline styles exist.
    csp, = page.query("head > meta[http-equiv]")
    style, = page.query("head > style")
    style_text = style.to_text(strip=False)
    digest = base64.b64encode(hashlib.sha256(style_text.encode("utf-8")).digest()).decode("ascii")
    assert csp.attrs is not None
    assert csp.attrs["content"] == f"default-src 'none'; base-uri 'none'; form-action 'none'; style-src 'sha256-{digest}'"
    assert "overflow-wrap:anywhere" not in style_text
    assert "max-width:940px" in style_text
    assert "tabular-nums" in style_text
    assert not page.query("script, link, img, iframe, [style], [src]")

    # Auto-generated TOC links to every H2 including Sources & Limitations appendices.
    toc_links = page.query("nav.toc a")
    assert [a.attrs["href"] for a in toc_links if a.attrs] == ["#sec-1", "#sec-2", "#sec-3", "#sec-4"]
    h2_ids = [h.attrs["id"] for h in page.query("h2") if h.attrs]
    assert h2_ids == ["sec-1", "sec-2", "sec-3", "sec-4"]

    # Snake case is NOT italicized, bold wrapping inline code works, table alignments applied.
    assert "<em>batch</em>" not in html
    assert "max_batch_size" in html
    assert "<strong>bold <code>code_span</code></strong>" in html
    assert page.query("td.align-right")[0].to_text() == "36,480"
    assert page.query("td.align-center")[0].to_text() == "188.3"
    assert "a | b" in page.query("tbody tr td")[3].to_text()
    assert page.query("pre code")[0].to_text() == "x = '<script>alert(1)</script>'"

    # KPI cards rendered cleanly.
    kpi_cards = page.query(".kpi-grid .kpi-card")
    assert len(kpi_cards) == 4
    assert kpi_cards[0].query(".kpi-value")[0].to_text() == "142.5 ms"

    # Every generated inline <svg> is valid XML with zero script elements.
    svgs = page.query("figure.chart-card svg")
    assert len(svgs) == 4
    for svg_node in svgs:
        xml_str = svg_node.to_html()
        root = ET.fromstring(xml_str)
        assert root.tag.endswith("svg")
        assert "script" not in xml_str.lower()

    # Sources & Limitations appendices rendered since not already in markdown.
    assert "operator-evidence/0001" in html
    assert "Exploratory rank 1 trace unread." in html


def test_markdown_xss_links_images_and_raw_html_are_safely_escaped():
    from justhtml import JustHTML

    evil_md = (
        '# Report <script>alert("xss")</script>\n\n'
        '<img src=x onerror=alert(1)> <svg onload=alert(1)>\n\n'
        'See [click](javascript:alert(1)) and ![pic](https://evil.example/x.png).\n'
    )
    validated = evidence_report.validate_evidence_report_document(
        report_document(markdown=evil_md, html=""),
    )
    html = validated["html"]
    page = JustHTML(html, sanitize=False)
    assert not page.query("script, img, svg, a, [onerror], [onload], [href], [src]")
    assert "&lt;script&gt;" in html
    assert "javascript:" not in html
    assert "https://evil.example" not in html


def test_appendices_deduplicate_when_markdown_already_contains_sources_and_limitations():
    markdown = (
        "# Audit\n\n"
        "## Evidence Ledger\n\n"
        "| ID | Reference |\n| --- | --- |\n| S1 | repo/train.py |\n\n"
        "## Limitations\n\n"
        "- Rank 1 trace unavailable.\n"
    )
    doc = report_document(
        markdown=markdown,
        html="",
        sources=[{"id": "S1", "reference": "repo/train.py", "identity": "a" * 64, "coverage": "full"}],
        limitations=["Rank 1 trace unavailable."],
    )
    html = evidence_report.validate_evidence_report_document(doc)["html"]
    assert html.count('class="appendix-section"') == 0


def test_legacy_html_fragment_supports_upgraded_css_and_optional_kpis_charts():
    from justhtml import JustHTML

    doc = _doc_from_payload({
        "markdown": "# Ignored Title\n\nBody",
        "html": "<h1>Legacy Report Title</h1><p>Matched 27 samples.</p>",
        "sources": [],
        "limitations": [],
        "kpis": [{"label": "Samples", "value": "27", "tone": "positive"}],
        "charts": [{
            "kind": "comparison",
            "title": "Single-Value Comparison",
            "unit": "%",
            "items": [
                {"label": "Baseline", "value": 31.2},
                {"label": "Candidate", "value": 42.8, "tone": "positive"},
            ],
        }],
    })
    html = evidence_report.validate_evidence_report_document(doc)["html"]
    page = JustHTML(html, sanitize=False)
    assert page.query("head > title")[0].to_text() == "Legacy Report Title"
    assert len(page.query(".kpi-card")) == 1
    assert len(page.query("figure.chart-card svg")) == 1
    assert not page.query("script, [style]")


def test_chart_edge_cases_single_point_line_and_all_zero_bars():
    charts = [
        {"kind": "line", "title": "Single Point", "items": [{"label": "M0", "value": 42.0}]},
        {"kind": "bar", "title": "All Zeros", "items": [{"label": "A", "value": 0.0}, {"label": "B", "value": 0.0}]},
        {"kind": "stacked_bar", "title": "Single Segment", "items": [{"label": "Only", "value": 100.0}]},
        {
            "kind": "line",
            "title": "Many Points",
            "items": [{"label": f"Step {i}", "value": 100.0 - i * 1.5} for i in range(16)],
        },
    ]
    rendered = _report_html.render_charts(charts)
    assert rendered.count("<svg ") == 4
    # Extract each SVG fragment and ensure valid XML.
    start = 0
    while (idx := rendered.find("<svg ", start)) != -1:
        end = rendered.index("</svg>", idx) + len("</svg>")
        ET.fromstring(rendered[idx:end])
        start = end


@pytest.mark.parametrize(("updates", "field", "reason"), [
    ({"kpis": "not-a-list"}, "kpis", "expected_list"),
    ({"kpis": [{"label": "A", "value": "1"}] * (evidence_report.MAX_KPIS + 1)}, "kpis", "exceeds_max_items"),
    ({"kpis": [{"label": "A"}]}, "kpis[0]", "invalid_kpi"),
    ({"kpis": [{"label": "A", "value": "1", "extra": "x"}]}, "kpis[0]", "invalid_kpi"),
    ({"kpis": [{"label": " ", "value": "1"}]}, "kpis[0].label", "expected_nonempty_string"),
    ({"kpis": [{"label": "A", "value": "1", "tone": "purple"}]}, "kpis[0].tone", "invalid_tone"),
    ({"kpis": [{"label": "A", "value": "1", "delta": " "}]}, "kpis[0].delta", "expected_nonempty_string"),
    ({"charts": {}}, "charts", "expected_list"),
    (
        {"charts": [{"kind": "bar", "title": "T", "items": [{"label": "A", "value": 1}]}] * (evidence_report.MAX_CHARTS + 1)},
        "charts",
        "exceeds_max_items",
    ),
    ({"charts": [{"kind": "pie", "title": "T", "items": [{"label": "A", "value": 1}]}]}, "charts[0].kind", "invalid_chart_kind"),
    ({"charts": [{"kind": "bar", "title": "T", "items": []}]}, "charts[0].items", "expected_nonempty_list"),
    (
        {"charts": [{"kind": "bar", "title": "T", "items": [{"label": "A", "value": 1}] * (evidence_report.MAX_CHART_ITEMS + 1)}]},
        "charts[0].items",
        "exceeds_max_items",
    ),
    ({"charts": [{"kind": "bar", "title": "T", "items": [{"label": "A", "value": True}]}]}, "charts[0].items[0].value", "expected_finite_number"),
    ({"charts": [{"kind": "bar", "title": "T", "items": [{"label": "A", "value": "10"}]}]}, "charts[0].items[0].value", "expected_finite_number"),
    (
        {"charts": [{"kind": "comparison", "title": "T", "items": [{"label": "A", "value": 1, "secondary_value": False}]}]},
        "charts[0].items[0].secondary_value",
        "expected_finite_number",
    ),
    (
        {"charts": [{"kind": "stacked_bar", "title": "T", "items": [{"label": "A", "value": -1}]}]},
        "charts[0].items[0].value",
        "expected_nonnegative_number",
    ),
    (
        {"charts": [{"kind": "stacked_bar", "title": "T", "items": [{"label": "A", "value": 0}, {"label": "B", "value": 0}]}]},
        "charts[0].items",
        "expected_positive_total",
    ),
    (
        {"charts": [{"kind": "bar", "title": "T", "items": [{"label": "A", "value": 1, "tone": "bad"}]}]},
        "charts[0].items[0].tone",
        "invalid_tone",
    ),
])
def test_kpis_and_charts_strict_validation_and_retryability(updates, field, reason):
    leaf = {
        "path": "root/author",
        "readonly_safe": True,
        "permissions": {"read": [], "write": [], "shell": False, "network": []},
        "outputs": ["response"],
        "response_contract": evidence_report.EVIDENCE_REPORT_CONTRACT,
    }
    with pytest.raises(evidence_report.InvalidEvidenceReportError) as caught:
        evidence_report.validate_evidence_report_document(report_document(**updates))
    assert caught.value.field == field
    assert caught.value.reason == reason
    failure = {"failure_kind": evidence_report.INVALID_EVIDENCE_REPORT, "failure_diagnostic": caught.value.diagnostic()}
    assert _agent_receipts.retryable_response({}, leaf, failure) is True


@pytest.mark.parametrize("target", [
    "kpis[0].label",
    "kpis[0].value",
    "kpis[0].delta",
    "charts[0].title",
    "charts[0].subtitle",
    "charts[0].unit",
    "charts[0].primary_label",
    "charts[0].secondary_label",
    "charts[0].items[0].label",
    "charts[0].items[0].note",
])
def test_kpis_and_charts_enforce_secret_and_public_private_path_checks(target):
    def make_doc(value: str) -> dict:
        kpi = {"label": "safe", "value": "safe", "delta": "safe", "tone": "neutral"}
        item = {"label": "safe", "value": 1.0, "note": "safe"}
        chart = {
            "kind": "comparison",
            "title": "safe",
            "subtitle": "safe",
            "unit": "ms",
            "primary_label": "safe",
            "secondary_label": "safe",
            "items": [item],
        }
        if target.startswith("kpis[0]."):
            kpi[target.split(".")[1]] = value
        elif target.startswith("charts[0].items[0]."):
            item[target.split(".")[2]] = value
        else:
            chart[target.split(".")[1]] = value
        return report_document(kpis=[kpi], charts=[chart])

    for public in (False, True):
        with pytest.raises(evidence_report.InvalidEvidenceReportError, match="leaked_secret") as caught:
            evidence_report.validate_evidence_report_document(make_doc("ghp_" + "a" * 20), public_audience=public)
        assert caught.value.field == target

    # Private local paths allowed in internal reports, blocked in public reports.
    evidence_report.validate_evidence_report_document(make_doc("/home/alice/secret.py"), public_audience=False)
    with pytest.raises(evidence_report.InvalidEvidenceReportError, match="private_path_in_public_report") as caught:
        evidence_report.validate_evidence_report_document(make_doc("/home/alice/secret.py"), public_audience=True)
    assert caught.value.field == target


@pytest.mark.usefixtures("supported_headless_preflight")
def test_inspect_run_always_populates_report_html_when_author_leaves_html_empty(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"README.md": "demo"})
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    root = workflows.install_preset(state, "evidence-report")["root"]
    manifest, source = tmp_path / "manifest", tmp_path / "input"
    workflows.prepare_manifest(state.root, root["id"], root["version"], grant(), manifest)
    task = b"Summarize benchmark metrics"
    workflows.prepare_input_from_manifest(manifest, "root/author", task, source, 100_000)
    reply_payload = {
        "markdown": "# Benchmark Summary\n\n## Result\n\nStep time improved to `120 ms`.",
        "sources": [{"id": "S1", "reference": "task", "identity": sha256_bytes(task), "coverage": "brief"}],
        "limitations": ["Single sample."],
        "kpis": [{"label": "Step Time", "value": "120 ms", "tone": "positive"}],
        "charts": [{"kind": "bar", "title": "Latency", "unit": "ms", "items": [{"label": "Candidate", "value": 120.0}]}],
    }
    reply = {"summary": "Benchmark ready", **_doc_from_payload(reply_payload)}
    monkeypatch.setattr(AntigravityBackend, "command", lambda self, request: workspace_reply(request, reply))
    home = ["--home", str(state.root)]
    assert cli.main([*home, "workflow", "plumbing", "run-input", "demo", str(source), "--mode", "text-only"]) == 0
    live = json.loads(capsys.readouterr().out)
    assert live["evidentiary_status"] == "verified_refs"
    assert cli.main([*home, "workflow", "plumbing", "graph", "leaf", "demo", live["id"]]) == 0
    cold = json.loads(capsys.readouterr().out)
    rendered = cold["result"]["report_html"]
    assert rendered.startswith("<!doctype html>")
    assert "<title>Benchmark Summary</title>" in rendered
    assert '<nav class="toc"' in rendered
    assert "<svg " in rendered
    assert rendered == evidence_report.validate_evidence_report_document(reply)["html"]


def test_project_bind_accepts_inline_json_and_file_path(tmp_path, capsys):
    repo = tmp_path / "repo"
    init_git_repo(repo, {"README.md": "demo"})
    state = State(tmp_path / "state")
    projects.create(state, "demo", repo)
    home = ["--home", str(state.root)]

    # 1. Inline JSON object string works without creating a temp file.
    inline = json.dumps({"tool": "pi", "model": "google/gemini-4-neon"})
    assert cli.main([*home, "project", "bind", "demo", "inspector", "--binding", inline, "--revision", "1"]) == 0
    out_inline = json.loads(capsys.readouterr().out)
    assert out_inline["revision"] == 2
    assert out_inline["bindings"]["inspector"] == {"tool": "pi", "model": "google/gemini-4-neon"}

    # 2. Existing JSON file path continues to work.
    binding_file = tmp_path / "binding.json"
    binding_file.write_text(json.dumps({"tool": "codex", "model": "gpt-6.3-astra"}), encoding="utf-8")
    assert cli.main([*home, "project", "bind", "demo", "inspector", "--binding", str(binding_file), "--revision", "2"]) == 0
    out_file = json.loads(capsys.readouterr().out)
    assert out_file["revision"] == 3
    assert out_file["bindings"]["inspector"] == {"tool": "codex", "model": "gpt-6.3-astra"}

    # 3. Malformed inline JSON reports a clean CLI error without looking for a file named "{bad".
    assert cli.main([*home, "project", "bind", "demo", "inspector", "--binding", "{bad", "--revision", "3"]) == 2
    assert "ERROR:" in capsys.readouterr().err


def test_run_start_use_project_bindings_cli_flag_sets_routing_and_preserves_explicit_reason():
    parsed = cli.parser().parse_args(["run", "start", "cfg.yaml", "--use-project-bindings"])
    assert parsed.use_project_bindings is True
    parsed_default = cli.parser().parse_args(["run", "start", "cfg.yaml"])
    assert parsed_default.use_project_bindings is None

    base = {"project": "demo", "workflow": "evidence-report", "goal": "Generate report"}
    applied = engine._apply_start_overrides(base, engine.StartOptions(use_project_bindings=True))
    assert applied["routing"]["use_project_bindings"] is True
    assert applied["routing"]["allow_provider_switch"] is True
    assert applied["routing"]["backend_reason"]

    # Preserves an explicit backend_reason already set in YAML/profile.
    custom = {
        **base,
        "routing": {"allow_provider_switch": True, "backend_reason": "Pinned project inspector"},
    }
    applied_custom = engine._apply_start_overrides(custom, engine.StartOptions(use_project_bindings=True))
    assert applied_custom["routing"]["use_project_bindings"] is True
    assert applied_custom["routing"]["backend_reason"] == "Pinned project inspector"

    # When flag is omitted (None), existing YAML routing.use_project_bindings is untouched.
    yaml_bound = {
        **base,
        "routing": {
            "use_project_bindings": True,
            "allow_provider_switch": True,
            "backend_reason": "YAML binding",
        },
    }
    applied_none = engine._apply_start_overrides(yaml_bound, engine.StartOptions())
    assert applied_none["routing"]["use_project_bindings"] is True
    assert applied_none["routing"]["backend_reason"] == "YAML binding"


@pytest.mark.usefixtures("supported_headless_preflight")
def test_end_to_end_cli_bind_inline_init_and_start_use_project_bindings(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    repo = tmp_path / "my-repo"
    init_git_repo(repo, {"README.md": "demo"})
    state = State(home)
    projects.create(state, "my-proj", repo)
    prefix = ["--home", str(home)]

    # 1. Bind inspector role via inline JSON (no temp file needed).
    binding = json.dumps({"tool": "codex", "model": "gpt-6.3-astra", "reasoning_effort": "xhigh"})
    assert cli.main([*prefix, "project", "bind", "my-proj", "inspector", "--binding", binding, "--revision", "1"]) == 0
    capsys.readouterr()

    # 2. Generate starter config via `run init` inside the repo (auto-detects my-proj).
    cfg_path = tmp_path / "report.yaml"
    monkeypatch.chdir(repo)
    assert cli.main([*prefix, "run", "init", "--workflow", "evidence-report", "--out", str(cfg_path)]) == 0
    capsys.readouterr()
    assert "project: my-proj\n" in cfg_path.read_text(encoding="utf-8")

    # 3. Admit via `run start --use-project-bindings --no-advance` with zero YAML edits.
    assert cli.main([
        *prefix, "run", "start", str(cfg_path),
        "--mode", "text-only", "--use-project-bindings", "--no-advance",
    ]) == 0
    run = json.loads(capsys.readouterr().out)
    assert run["project"] == "my-proj"
    assert run["config"]["routing"]["use_project_bindings"] is True
    assert run["config"]["routing"]["allow_provider_switch"] is True
    assert run["admission"]["routes"] == [{
        "path": "root/author",
        "tool": "codex",
        "model": "gpt-6.3-astra",
        "source": "project-binding:inspector",
        "mode": "text-only",
        "requested_effort": None,
        "effective_effort": "xhigh",
    }]


def test_run_init_autodetects_registered_project_from_cwd(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    outer_repo = tmp_path / "workspace"
    inner_repo = outer_repo / "nested"
    other_dir = tmp_path / "unregistered"
    other_dir.mkdir()
    init_git_repo(outer_repo, {"README.md": "outer"})
    init_git_repo(inner_repo, {"README.md": "inner"})
    sub_dir = outer_repo / "src" / "pkg"
    sub_dir.mkdir(parents=True)

    state = State(home)
    projects.create(state, "outer-proj", outer_repo)
    projects.create(state, "inner-proj", inner_repo)

    # 1. Exact repo root match.
    monkeypatch.chdir(outer_repo)
    assert cli.main(["--home", str(home), "run", "init", "--workflow", "evidence-report"]) == 0
    cfg = profiles.parse_config_bytes(capsys.readouterr().out.encode(), ".yaml", require_goal=True)
    assert cfg["project"] == "outer-proj" and cfg["workflow"] == "evidence-report"

    # 2. Subdirectory inside registered repo matches parent repo.
    monkeypatch.chdir(sub_dir)
    assert cli.main(["--home", str(home), "run", "init"]) == 0
    cfg = profiles.parse_config_bytes(capsys.readouterr().out.encode(), ".yaml", require_goal=True)
    assert cfg["project"] == "outer-proj"

    # 3. Nested repo picks the deepest (most specific) matching project.
    monkeypatch.chdir(inner_repo)
    assert cli.main(["--home", str(home), "run", "init"]) == 0
    cfg = profiles.parse_config_bytes(capsys.readouterr().out.encode(), ".yaml", require_goal=True)
    assert cfg["project"] == "inner-proj"

    # 4. Unmatched directory falls back to 'demo'.
    monkeypatch.chdir(other_dir)
    assert cli.main(["--home", str(home), "run", "init"]) == 0
    cfg = profiles.parse_config_bytes(capsys.readouterr().out.encode(), ".yaml", require_goal=True)
    assert cfg["project"] == "demo"

    # 5. Missing home falls back to 'demo' without creating state directory.
    missing_home = tmp_path / "no-such-home"
    monkeypatch.chdir(outer_repo)
    assert cli.main(["--home", str(missing_home), "run", "init"]) == 0
    cfg = profiles.parse_config_bytes(capsys.readouterr().out.encode(), ".yaml", require_goal=True)
    assert cfg["project"] == "demo" and not missing_home.exists()


def test_overhauled_report_skills_cover_host_html_kpis_charts_and_optimization_sections():
    evidence_skill = (_PRESETS_ROOT / "skills" / "ergora-evidence-report" / "SKILL.md").read_text(encoding="utf-8")
    assert "Do not hand-write duplicate HTML" in evidence_skill
    assert '"kpis"' in evidence_skill and '"charts"' in evidence_skill
    assert "stacked_bar" in evidence_skill

    opt_skill = (_PRESETS_ROOT / "skills" / "ergora-optimization-report" / "SKILL.md").read_text(encoding="utf-8")
    template = (
        _PRESETS_ROOT / "skills" / "ergora-optimization-report" / "references" / "optimization-report-template.md"
    ).read_text(encoding="utf-8")
    for required_topic in (
        "Executive KPIs",
        "Matched Baseline vs Candidate",
        "Single-Step Timeline Decomposition",
        "Core Operator Families",
        "Module Diagnosis",
        "Milestone Progression",
        "Retrospective Reflection",
        "Evidence Ledger",
    ):
        assert required_topic in opt_skill
        assert required_topic in template
