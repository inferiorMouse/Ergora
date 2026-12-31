"""Validate report responses before accepting or replaying an Agent result."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from html import escape, unescape
from typing import Any

from ergora.definitions import _report_html
from ergora.definitions.agents import MAX_RESULT_BYTES, SUMMARY_FIELDS, response_text
from ergora.definitions.graph_contracts import EVIDENCE_REPORT_CONTRACT
from ergora.identity import git_oid, nonblank_text, sha256
from ergora.storage.assets import parse_json

INVALID_EVIDENCE_REPORT = "invalid_evidence_report"
PROVENANCE_FIELDS = (
    "evidentiary_status",
    "resolved_sources",
    "unresolved_sources",
    "phantom_citations",
    "uncited_sources",
    "unreconciled_visual_values",
)
_SOURCE_FIELDS = {"id", "reference", "identity", "coverage"}
_REQUIRED_FIELDS = frozenset({"markdown", "sources", "limitations"})
_OPTIONAL_FIELDS = frozenset({"html", "kpis", "charts"})
_ALLOWED_FIELDS = _REQUIRED_FIELDS | _OPTIONAL_FIELDS
VALID_TONES = frozenset({"neutral", "positive", "warning", "negative"})
VALID_CHART_KINDS = frozenset({"bar", "comparison", "stacked_bar", "line"})
MAX_KPIS = 16
MAX_CHARTS = 12
MAX_CHART_ITEMS = 32
_KPI_REQUIRED = frozenset({"label", "value"})
_KPI_ALLOWED = frozenset({"label", "value", "delta", "tone"})
_CHART_REQUIRED = frozenset({"kind", "title", "items"})
_CHART_ALLOWED = frozenset({"kind", "title", "subtitle", "unit", "items", "primary_label", "secondary_label"})
_CHART_ITEM_REQUIRED = frozenset({"label", "value"})
_CHART_ITEM_ALLOWED = frozenset({"label", "value", "secondary_value", "note", "tone"})


class InvalidEvidenceReportError(ValueError):
    def __init__(self, field: str, reason: str, *, limit: int | None = None, actual: int | None = None,
                 line: int | None = None, column: int | None = None) -> None:
        location = f" at line {line} column {column}" if line is not None and column is not None else ""
        super().__init__(f"Invalid evidence report: {field} ({reason}{location})")
        self.field = field
        self.reason = reason
        self.limit = limit
        self.actual = actual
        self.line = line
        self.column = column

    def diagnostic(self) -> dict[str, Any]:
        return {key: value for key, value in (
            ("field", self.field), ("reason", self.reason), ("limit", self.limit), ("actual", self.actual),
            ("line", self.line), ("column", self.column),
        ) if value is not None}


def is_evidence_report_leaf(leaf: dict[str, Any]) -> bool:
    return "capability" not in leaf and leaf.get("response_contract") == EVIDENCE_REPORT_CONTRACT


def _structured_audience(obj: Any) -> bool | None:
    if isinstance(obj, dict):
        audience = str(obj.get("audience", "")).strip().lower()
        if audience in {"public", "external"} or obj.get("public") is True:
            return True
        if audience in {"internal", "private"} or obj.get("public") is False:
            return False
    return None


_DIRECTIVE = r"audience\s*[:=]\s*(public|external|private|internal)"


def _task_audience(task: str | bytes) -> bool | None:
    text = task.decode("utf-8-sig") if isinstance(task, bytes) else task.lstrip("\ufeff")
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        obj = None
    if isinstance(obj, dict):
        if (choice := _structured_audience(obj)) is not None:
            return choice
        if (choice := _structured_audience(obj.get("inputs"))) is not None:
            return choice
        if not isinstance(obj.get("task"), str):
            return None
        text = obj["task"].lstrip("\ufeff")
    for pattern in (rf"^\s*{_DIRECTIVE}\s*$", rf"\b{_DIRECTIVE}\b"):
        if directives := re.findall(pattern, text, re.I | re.M):
            return any(value.lower() in {"public", "external"} for value in directives)
    if re.search(
        r"(?<!\bnot\s)(?<!\bnon-)(?<!\bno\s)\b(?:public|external)\s+(?:report|view|audience|release|summary)\b", text, re.I,
    ):
        return True
    return None


def public_audience_from_task(task_text: str | bytes | None, *, inputs_extra: dict[str, Any] | None = None) -> bool:
    if (choice := _structured_audience(inputs_extra)) is not None:
        return choice
    return _task_audience(task_text or "") is True


def public_audience_from_initial_context(initial_context: dict[str, Any]) -> bool:
    """Resolve only operator instructions before rendering attachments or upstream results."""
    if (choice := _structured_audience(initial_context.get("extra"))) is not None:
        return choice
    fields = (initial_context.get("task_text"), (initial_context.get("task_file") or {}).get("text"),
              initial_context.get("goal"))
    return any(_task_audience(text) is True for text in fields if text)


def check_envelope_audience(envelope: dict[str, Any]) -> bool | None:
    """Check the frozen decision against any explicit operator choice."""
    if "public_audience" not in envelope:
        return None
    public = envelope["public_audience"]
    choice = _structured_audience(envelope.get("inputs_extra"))
    if type(public) is not bool or (choice is not None and choice is not public):
        raise ValueError("Invalid frozen leaf envelope: public_audience")
    return public


def public_audience_from_input(task: str | bytes, envelope: dict[str, Any] | None, *, trusted_envelope: bool = False) -> bool:
    """Only authenticated envelopes can distinguish operator instructions from inline attachments."""
    if envelope is not None and (public := check_envelope_audience(envelope)) is not None:
        if not trusted_envelope and _structured_audience(envelope.get("inputs_extra")) is None:
            task_choice = _task_audience(task)
            if task_choice is not None and task_choice is not public:
                raise ValueError("Invalid frozen leaf envelope: public_audience")
        return public
    return public_audience_from_task(task, inputs_extra=(envelope or {}).get("inputs_extra"))


_REPORT_TAGS = {
    "h1", "h2", "h3", "h4", "h5", "h6", "p", "br", "hr", "blockquote", "pre", "code", "kbd", "samp",
    "strong", "em", "b", "i", "small", "sub", "sup", "mark", "del", "ins", "ul", "ol", "li", "dl", "dt", "dd",
    "table", "caption", "thead", "tbody", "tfoot", "tr", "th", "td", "details", "summary", "section", "div", "span",
}
_REPORT_MARKUP = re.compile(r"</?(?:" + "|".join(sorted(_REPORT_TAGS)) + r")\s*/?>", re.I | re.ASCII)
_REPORT_STYLE = _report_html.REPORT_CSS
STATIC_HTML_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'"
_CLOSING_STYLE_RE = re.compile(r"</\s*style", re.I)


def render_static_html_document(
    title: str,
    body_html: str,
    *,
    extra_css: str = "",
    csp: str | None = None,
) -> str:
    """Wrap trusted or pre-escaped HTML body markup in a strict static-CSP HTML5 document."""
    if "\x00" in title or "\x00" in body_html or "\x00" in extra_css:
        raise ValueError("Static HTML document cannot contain NUL bytes")
    if _CLOSING_STYLE_RE.search(extra_css):
        raise ValueError("extra_css cannot contain a closing </style> tag")
    style = f"{_REPORT_STYLE}\n{extra_css}" if extra_css else _REPORT_STYLE
    policy = STATIC_HTML_CSP if csp is None else csp
    if any(ch in policy for ch in ('"', "<", ">", "\r", "\n", "\x00")):
        raise ValueError("Invalid Content-Security-Policy header value")
    safe_title = escape(title, quote=True)
    return f"""<!doctype html>
<html><head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{policy}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{safe_title}</title>
<style>{style}</style>
</head><body><main>{body_html}</main></body></html>"""


def _render_html(
    fragment: str,
    public: bool,
    *,
    kpis: Iterable[Mapping[str, Any]] = (),
    charts: Iterable[Mapping[str, Any]] = (),
) -> str:
    """Only the host supplies document structure, policy and styles."""
    import nh3

    # Check the original (including rejected attributes) and text joined across inline markup.
    _check_text("html", fragment, public)
    try:
        decoded = unescape(fragment)
    except ValueError:
        raise InvalidEvidenceReportError("html", "malformed_entity") from None
    _check_text("html", decoded, public)
    body = nh3.clean(fragment, tags=_REPORT_TAGS, attributes={}, url_schemes=set(), url_relative="deny", link_rel=None)
    text = nh3.clean(body, tags=set(), attributes={})
    _check_text("html", unescape(text), public)
    # Reject unsupported author markup rather than silently deleting reported evidence.
    if not text.strip() or "<" in _REPORT_MARKUP.sub("", fragment) or "\x00" in fragment:
        raise InvalidEvidenceReportError("html", "expected_passive_fragment")
    title = _report_html.extract_title_from_html(body)
    extra_parts = [
        _report_html.render_kpis(list(kpis)),
        _report_html.render_charts(list(charts)),
    ]
    full_body = body + "".join(part for part in extra_parts if part)
    return render_static_html_document(title, full_body, csp=_report_html.REPORT_STYLE_CSP)


def _render_markdown_document(payload: Mapping[str, Any]) -> str:
    """Deterministically render a full offline HTML page from Markdown and structured visuals."""
    title, body = _report_html.render_markdown_report_body(
        payload["markdown"],
        sources=payload["sources"],
        limitations=payload["limitations"],
        kpis=payload.get("kpis", ()),
        charts=payload.get("charts", ()),
    )
    return render_static_html_document(title, body, csp=_report_html.REPORT_STYLE_CSP)


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _payload(document: dict[str, Any]) -> dict[str, Any]:
    text = response_text(document)
    field = "artifacts.response"
    if not text:
        raise InvalidEvidenceReportError(field, "missing_or_empty")
    try:
        size = len(text.encode())
    except UnicodeEncodeError as error:
        raise InvalidEvidenceReportError(field, "invalid_utf8") from error
    if size > MAX_RESULT_BYTES:
        raise InvalidEvidenceReportError(field, "exceeds_max_bytes", limit=MAX_RESULT_BYTES, actual=size)
    if text.lstrip().startswith("```") or text.rstrip().endswith("```"):
        raise InvalidEvidenceReportError(field, "markdown_fence")
    try:
        payload = parse_json(text, "Evidence report", finite=True, bounded=True)
        # JSON escapes can encode lone surrogates even in an ASCII wire response.
        json.dumps(payload, ensure_ascii=False).encode()
    except UnicodeEncodeError as error:
        raise InvalidEvidenceReportError(field, "invalid_utf8") from error
    except json.JSONDecodeError as error:
        raise InvalidEvidenceReportError(field, "invalid_json", line=error.lineno, column=error.colno) from None
    except (ValueError, RecursionError):
        raise InvalidEvidenceReportError(field, "invalid_json") from None
    if not isinstance(payload, dict) or not set(payload) >= _REQUIRED_FIELDS or (set(payload) - _ALLOWED_FIELDS):
        raise InvalidEvidenceReportError(field, "expected_four_fields")
    return payload


_SECRET = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|\bghp_[A-Za-z0-9]{20,}\b|\bglpat-[A-Za-z0-9_-]{10,}\b"
    r"|\bAKIA[0-9A-Z]{16}\b|\bBearer\s+[A-Za-z0-9._-]{20,}\b"
)
_PRIVATE_PATH = re.compile(r"""(?:/(?:home|Users|root)/|(?i:[A-Za-z]:[/\\]users[/\\]|file:///))[^\s"'<>)]+""")


def _check_text(field: str, value: str, public: bool) -> None:
    if _SECRET.search(value):
        raise InvalidEvidenceReportError(field, "leaked_secret")
    if public and _PRIVATE_PATH.search(value):
        raise InvalidEvidenceReportError(field, "private_path_in_public_report")
    if field != "html" and "\x00" in value:
        raise InvalidEvidenceReportError(field, "invalid_control_char")


def _check_optional_text(field: str, value: Any, public: bool) -> None:
    if not isinstance(value, str):
        raise InvalidEvidenceReportError(field, "expected_nonempty_string")
    if value == "":
        return
    if not value.strip():
        raise InvalidEvidenceReportError(field, "expected_nonempty_string")
    _check_text(field, value, public)


def _check_sources(sources: Any, public: bool) -> None:
    if not isinstance(sources, list):
        raise InvalidEvidenceReportError("sources", "expected_list")
    for index, source in enumerate(sources):
        if not isinstance(source, dict) or set(source) != _SOURCE_FIELDS or not all(map(_nonempty, source.values())):
            raise InvalidEvidenceReportError(f"sources[{index}]", "expected_four_nonempty_strings")
        for key, value in source.items():
            _check_text(f"sources[{index}].{key}", value, public)


def _check_kpis(kpis: Any, public: bool) -> None:
    if not isinstance(kpis, list):
        raise InvalidEvidenceReportError("kpis", "expected_list")
    if len(kpis) > MAX_KPIS:
        raise InvalidEvidenceReportError("kpis", "exceeds_max_items", limit=MAX_KPIS, actual=len(kpis))
    for index, item in enumerate(kpis):
        if not isinstance(item, dict) or not set(item) >= _KPI_REQUIRED or (set(item) - _KPI_ALLOWED):
            raise InvalidEvidenceReportError(f"kpis[{index}]", "invalid_kpi")
        for key in ("label", "value"):
            if not _nonempty(item[key]):
                raise InvalidEvidenceReportError(f"kpis[{index}].{key}", "expected_nonempty_string")
            _check_text(f"kpis[{index}].{key}", item[key], public)
        if "delta" in item:
            _check_optional_text(f"kpis[{index}].delta", item["delta"], public)
        if "tone" in item and (not isinstance(item["tone"], str) or item["tone"] not in VALID_TONES):
            raise InvalidEvidenceReportError(f"kpis[{index}].tone", "invalid_tone")


def _check_chart_item(prefix: str, kind: str, entry: Any, public: bool) -> float:
    if not isinstance(entry, dict) or not set(entry) >= _CHART_ITEM_REQUIRED or (set(entry) - _CHART_ITEM_ALLOWED):
        raise InvalidEvidenceReportError(prefix, "invalid_chart_item")
    if not _nonempty(entry["label"]):
        raise InvalidEvidenceReportError(f"{prefix}.label", "expected_nonempty_string")
    _check_text(f"{prefix}.label", entry["label"], public)
    value = entry["value"]
    if not _is_finite_number(value):
        raise InvalidEvidenceReportError(f"{prefix}.value", "expected_finite_number")
    if kind == "stacked_bar" and value < 0:
        raise InvalidEvidenceReportError(f"{prefix}.value", "expected_nonnegative_number")
    if "secondary_value" in entry and not _is_finite_number(entry["secondary_value"]):
        raise InvalidEvidenceReportError(f"{prefix}.secondary_value", "expected_finite_number")
    if "note" in entry:
        _check_optional_text(f"{prefix}.note", entry["note"], public)
    if "tone" in entry and (not isinstance(entry["tone"], str) or entry["tone"] not in VALID_TONES):
        raise InvalidEvidenceReportError(f"{prefix}.tone", "invalid_tone")
    return float(value)


def _check_single_chart(index: int, chart: Any, public: bool) -> None:
    prefix = f"charts[{index}]"
    if not isinstance(chart, dict) or not set(chart) >= _CHART_REQUIRED or (set(chart) - _CHART_ALLOWED):
        raise InvalidEvidenceReportError(prefix, "invalid_chart")
    kind = chart["kind"]
    if not isinstance(kind, str) or kind not in VALID_CHART_KINDS:
        raise InvalidEvidenceReportError(f"{prefix}.kind", "invalid_chart_kind")
    if not _nonempty(chart["title"]):
        raise InvalidEvidenceReportError(f"{prefix}.title", "expected_nonempty_string")
    _check_text(f"{prefix}.title", chart["title"], public)
    for opt_key in ("subtitle", "unit", "primary_label", "secondary_label"):
        if opt_key in chart:
            _check_optional_text(f"{prefix}.{opt_key}", chart[opt_key], public)
    items = chart["items"]
    if not isinstance(items, list) or not items:
        raise InvalidEvidenceReportError(f"{prefix}.items", "expected_nonempty_list")
    if len(items) > MAX_CHART_ITEMS:
        raise InvalidEvidenceReportError(f"{prefix}.items", "exceeds_max_items", limit=MAX_CHART_ITEMS, actual=len(items))
    stacked_total = sum(_check_chart_item(f"{prefix}.items[{j}]", kind, entry, public) for j, entry in enumerate(items))
    if kind == "stacked_bar" and stacked_total <= 0:
        raise InvalidEvidenceReportError(f"{prefix}.items", "expected_positive_total")


def _check_charts(charts: Any, public: bool) -> None:
    if not isinstance(charts, list):
        raise InvalidEvidenceReportError("charts", "expected_list")
    if len(charts) > MAX_CHARTS:
        raise InvalidEvidenceReportError("charts", "exceeds_max_items", limit=MAX_CHARTS, actual=len(charts))
    for index, chart in enumerate(charts):
        _check_single_chart(index, chart, public)


def _check_summaries(
    document: dict[str, Any],
    summary: str | None,
    extra_summaries: Iterable[str | tuple[str, str]],
    public: bool,
) -> None:
    if isinstance(summary, str):
        _check_text("summary", summary, public)
    for key in SUMMARY_FIELDS:
        value = document.get(key)
        if isinstance(value, str) and value:
            _check_text(key, value, public)
    for item in extra_summaries:
        field, text = ("summary", item) if isinstance(item, str) else item
        _check_text(field, text, public)


def _check_limitations(limitations: Any, public: bool) -> None:
    if not isinstance(limitations, list) or not all(map(_nonempty, limitations)):
        raise InvalidEvidenceReportError("limitations", "expected_nonempty_strings")
    for index, text in enumerate(limitations):
        _check_text(f"limitations[{index}]", text, public)


def validate_evidence_report_document(
    document: dict[str, Any], *, summary: str | None = None,
    extra_summaries: Iterable[str | tuple[str, str]] = (), public_audience: bool = False,
) -> dict[str, Any]:
    _check_summaries(document, summary, extra_summaries, public_audience)
    payload = _payload(document)
    if not _nonempty(payload["markdown"]):
        raise InvalidEvidenceReportError("markdown", "expected_nonempty_string")
    _check_text("markdown", payload["markdown"], public_audience)
    _check_sources(payload["sources"], public_audience)
    _check_limitations(payload["limitations"], public_audience)
    if "kpis" in payload:
        _check_kpis(payload["kpis"], public_audience)
    if "charts" in payload:
        _check_charts(payload["charts"], public_audience)
    html = payload.get("html", "")
    if not isinstance(html, str) or (html != "" and not _nonempty(html)):
        raise InvalidEvidenceReportError("html", "expected_fragment_or_empty_string")
    if html != "":
        payload["html"] = _render_html(
            html,
            public_audience,
            kpis=payload.get("kpis", ()),
            charts=payload.get("charts", ()),
        )
    else:
        payload["html"] = _render_markdown_document(payload)
    return payload


def _source_locations(source: Mapping[str, Any]) -> set[str]:
    locations = {source[key] for key in ("uri", "path", "reference", "name") if _nonempty(source.get(key))}
    if isinstance(source.get("aliases"), list | tuple):
        locations.update(value for value in source["aliases"] if _nonempty(value))
    if git_oid(source.get("commit")) and _nonempty(source.get("path")):
        locations.add(f"{source['commit']}:{source['path']}")
    return locations


def check_inline_sources(envelope: dict) -> None:
    """Inline aliases come from the host's fitted task, outside operator-controlled parameters."""
    records = envelope.get("report_sources", [])
    if (not isinstance(records, list) or ("report_sources" in envelope and "public_audience" not in envelope)
            or any(not isinstance(row, dict) or row.keys() != {"aliases", "sha256"} or not sha256(row["sha256"])
                   or not isinstance(row["aliases"], list) or not row["aliases"]
                   or not all(map(nonblank_text, row["aliases"])) for row in records)):
        raise ValueError("Invalid frozen report source inventory")


def _source_pin(source: Mapping[str, Any]) -> str | None:
    """An omitted pin is empty. Invalid or contradictory pins cannot resolve."""
    pins = set()
    for key in ("identity", "sha256", "file_sha256", "digest"):
        if key not in source or (key == "identity" and source[key] == "not supplied"):
            continue
        value = source[key]
        if not _nonempty(value):
            return None
        digest = re.fullmatch(r"(?:sha256[:=]\s*)?([0-9a-f]{64})", value, re.I)
        pins.add(digest[1].lower() if digest else value)
    return next(iter(pins), "") if len(pins) <= 1 else None


def _frozen_records(
    sources: Iterable[Mapping[str, Any] | str] | Mapping[str, Any],
) -> Iterable[tuple[str | None, Mapping[str, Any]]]:
    if isinstance(sources, Mapping):
        # Attachment inventories are keyed by URI. A plain reference-to-digest index also suffices.
        for reference, item in sources.items():
            if isinstance(reference, str):
                yield reference, item if isinstance(item, Mapping) else {"sha256": item}
    else:
        for item in sources:
            yield None, {"reference": item} if isinstance(item, str) else item


_FENCED_CODE_RE = re.compile(r"(?m)^[ \t]{0,3}(`{3,}|~{3,})[^\n]*\n.*?\n[ \t]{0,3}\1[ \t]*$", re.S)
_REF_DEF_RE = re.compile(
    r"(?m)^[ \t]{0,3}\[[^\]\n]+\]:[ \t]+(?:<[^>\n]+>|(?:https?://|file://|/|#|\.{1,2}/)\S+)"
    r"(?:[ \t]+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^)\n]*\)))?[ \t]*$"
)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_SINGLE_CODE_CITE_RE = re.compile(r"^`\[[^`\[\]\n]+\]`$")
_BRACKET_REF_RE = re.compile(r"(?<!\!)\[([^\[\]\n]+)\](?!\()")
_PREFIX_NUM_ID_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*?)\d+$")
_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?(?![0-9_]|[eE][+-]?\d|\.\d)"
)


def _canonical_number(raw: str | int | float) -> str:
    try:
        value = Decimal(str(raw).strip().replace(",", "").lstrip("+"))
    except InvalidOperation:
        return str(raw).strip()
    sign, digits, exp = value.as_tuple()
    if not isinstance(exp, int):
        return str(raw).strip()
    digits_str = "".join(str(d) for d in digits).lstrip("0")
    if not digits_str:
        return "0"
    stripped = digits_str.rstrip("0")
    exp += len(digits_str) - len(stripped)
    prefix = "-" if sign else ""
    adjusted = exp + len(stripped) - 1
    if abs(adjusted) > 30:
        mantissa = f"{stripped[0]}.{stripped[1:]}" if len(stripped) > 1 else stripped
        return f"{prefix}{mantissa}e{adjusted:+d}"
    if exp >= 0:
        return f"{prefix}{stripped}{'0' * exp}"
    split = len(stripped) + exp
    if split > 0:
        return f"{prefix}{stripped[:split]}.{stripped[split:]}"
    return f"{prefix}0.{'0' * (-split)}{stripped}"


def _citation_pattern(declared_ids: Iterable[str]) -> re.Pattern[str]:
    patterns = [r"(?:S|SRC|REF|E|R|C|F)[-_]?\d+"]
    for sid in declared_ids:
        if match := _PREFIX_NUM_ID_RE.fullmatch(sid):
            patterns.append(re.escape(match.group(1)) + r"\d+")
        elif re.fullmatch(r"[A-Z]", sid):
            patterns.append(r"[A-Z]")
        elif sid.isdigit():
            patterns.append(r"\d+")
    return re.compile(r"^(?:" + "|".join(dict.fromkeys(patterns)) + r")$")


def reconcile_report(report: Mapping[str, Any], *, redact: bool = False) -> dict[str, list[Any]]:
    """Reconcile inline Markdown citations and KPI/chart numbers against declared sources and prose."""
    markdown = report.get("markdown")
    if not isinstance(markdown, str):
        return {"phantom_citations": [], "uncited_sources": [], "unreconciled_visual_values": []}
    declared_positions: dict[str, int] = {}
    for pos, source in enumerate(report.get("sources") or ()):
        sid = source.get("id") if isinstance(source, Mapping) else None
        if isinstance(sid, str) and sid not in declared_positions:
            declared_positions[sid] = pos

    unfenced = _FENCED_CODE_RE.sub("", markdown)
    prose = _INLINE_CODE_RE.sub(
        lambda m: m.group(0)[1:-1] if _SINGLE_CODE_CITE_RE.fullmatch(m.group(0)) else "",
        _REF_DEF_RE.sub("", unfenced),
    )
    cite_re = _citation_pattern(declared_positions)
    cited: set[str] = set()
    phantom: list[str] = []
    seen_phantom: set[str] = set()
    for group in _BRACKET_REF_RE.findall(prose):
        for token in re.split(r"\s*[,;]\s*", group.strip()):
            if not token:
                continue
            if token in declared_positions:
                cited.add(token)
            elif cite_re.fullmatch(token) and token not in seen_phantom:
                seen_phantom.add(token)
                phantom.append(token)
    phantom_out = [f"phantom#{index}" for index in range(1, len(phantom) + 1)] if redact else phantom
    uncited: list[Any] = [
        {"index": pos} if redact else sid for sid, pos in declared_positions.items() if sid not in cited
    ]

    md_numbers = {_canonical_number(tok) for tok in _NUMBER_RE.findall(unfenced)}
    unreconciled: list[dict[str, Any]] = []
    for idx, kpi in enumerate(report.get("kpis") or ()):
        raw_val = kpi.get("value") if isinstance(kpi, Mapping) else None
        if isinstance(raw_val, str):
            tokens = _NUMBER_RE.findall(raw_val)
            if tokens and any(_canonical_number(tok) not in md_numbers for tok in tokens):
                entry: dict[str, Any] = {"field": f"kpis[{idx}].value"}
                if not redact:
                    entry["value"] = raw_val
                unreconciled.append(entry)
    for c_idx, chart in enumerate(report.get("charts") or ()):
        for i_idx, item in enumerate((chart.get("items") or ()) if isinstance(chart, Mapping) else ()):
            for key in ("value", "secondary_value"):
                if (isinstance(item, Mapping) and key in item and _is_finite_number(item[key])
                        and _canonical_number(item[key]) not in md_numbers):
                    field = f"charts[{c_idx}].items[{i_idx}].{key}"
                    unreconciled.append({"field": field} if redact else {"field": field, "value": item[key]})
    return {
        "phantom_citations": phantom_out,
        "uncited_sources": uncited,
        "unreconciled_visual_values": unreconciled,
    }


def assess_report_sources(
    document: dict[str, Any], *, frozen_sources: Iterable[Mapping[str, Any] | str] | Mapping[str, Any],
    redact: bool = False,
) -> dict[str, Any]:
    """Match only authorized originals. Public diagnostics identify citations by zero-based index."""
    report = validate_evidence_report_document(document) if "artifacts" in document else document
    by_location: dict[str, set[int]] = {}
    by_id: dict[str, set[int]] = {}
    id_only = set()
    pins: list[set[str]] = []
    for index, (reference, record) in enumerate(_frozen_records(frozen_sources)):
        pin = _source_pin(record)
        identities = {"", pin} if pin is not None else set()
        if identities and git_oid(record.get("git_object")):
            identities.add(record["git_object"])
        pins.append(identities)
        locations = _source_locations(record)
        if sha256(pin):
            locations.update((str(pin), f"sha256:{pin}"))
        if reference:
            locations.add(reference)
        for location in locations:
            by_location.setdefault(location, set()).add(index)
        if _nonempty(record.get("id")):
            by_id.setdefault(record["id"], set()).add(index)
            if not locations:
                id_only.add(index)

    resolved, unresolved = [], []
    for position, source in enumerate(report["sources"]):
        # A report-local citation label need not be a run ID. Bound locators must agree on one record.
        matches = [by_location.get(source[key], set()) for key in ("uri", "path") if key in source]
        if "reference" in source:
            ref = source["reference"]
            matches.append(by_location.get(ref, set()) | by_id.get(ref, set()))
        if source.get("id") in by_id:
            ids = by_id[source["id"]]
            if matches and not any(matches) and "uri" not in source and "path" not in source:
                # An ID-only record can use a descriptive reference in the v1 response.
                matches = [ids & id_only]
            else:
                matches.append(ids)
        candidates = set.intersection(*matches) if matches else set()
        claimed = _source_pin(source)
        matching_records = {i for i in candidates if claimed in pins[i]}
        if len(matching_records) == 1:
            resolved.append({"index": position} if redact else source)
        else:
            reason = ("ambiguous" if matching_records else "identity_mismatch" if candidates else "not_in_scope")
            unresolved.append({"index": position, "reason": reason} if redact else source)
    reconciled = reconcile_report(report, redact=redact)
    status = "verified_refs" if resolved and not unresolved and not reconciled["phantom_citations"] else "unverified"
    return {
        "resolved_sources": resolved,
        "unresolved_sources": unresolved,
        "evidentiary_status": status,
        **reconciled,
    }


def provenance(record: Mapping[str, Any]) -> dict[str, Any]:
    """Select only host-derived metadata, preserving the four-field model response."""
    if record.get("evidentiary_status") not in ("verified_refs", "unverified"):
        raise ValueError("Missing report provenance assessment")
    return {key: record[key] for key in PROVENANCE_FIELDS}
