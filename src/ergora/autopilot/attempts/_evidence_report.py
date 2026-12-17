"""Validate report responses before accepting or replaying an Agent result."""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from typing import Any

from ergora.autopilot.inputs._receipt_inputs import MAX_RESULT_BYTES, response_text
from ergora.autopilot.policy._types import EVIDENCE_REPORT_CONTRACT
from ergora.storage.assets import parse_json

INVALID_EVIDENCE_REPORT = "invalid_evidence_report"
_FORBIDDEN = {"script", "iframe", "form", "object", "embed", "base"}
_RAW_TAG = re.compile(r"<\s*(?:script|iframe|form|object|embed|base)\b", re.I)
_ASSETS = {"link", "script", "style", "img", "image", "use", "source", "audio", "video", "track",
           "feimage", "iframe", "object", "embed"}
_STRUCTURE = ("html", "head", "/head", "body", "/body", "/html")
_SOURCE_FIELDS = {"id", "reference", "identity", "coverage"}


class InvalidEvidenceReportError(ValueError):
    def __init__(self, field: str, reason: str, *, limit: int | None = None, actual: int | None = None) -> None:
        super().__init__(f"Invalid evidence report: {field} ({reason})")
        self.field = field
        self.reason = reason
        self.limit = limit
        self.actual = actual

    def diagnostic(self) -> dict[str, Any]:
        return {key: value for key, value in (
            ("field", self.field), ("reason", self.reason), ("limit", self.limit), ("actual", self.actual),
        ) if value is not None}


def is_evidence_report_workflow(workflow: Any) -> bool:
    return isinstance(workflow, dict) and workflow.get("response_contract") == EVIDENCE_REPORT_CONTRACT


def is_evidence_report_leaf(run: dict[str, Any], leaf: dict[str, Any]) -> bool:
    return is_evidence_report_workflow(run.get("workflow")) and "capability" not in leaf


def _check_csp(content: str) -> None:
    policy = content.lower()
    if any(token in policy for token in ("//", "*", "'unsafe-eval'", "http:", "https:")):
        raise InvalidEvidenceReportError("html", "unsafe_csp")
    default_deny = False
    for directive in policy.split(";"):
        parts = directive.split()
        if not parts:
            continue
        name, sources = parts[0], parts[1:]
        if name == "default-src":
            default_deny = True
        if (name == "default-src" or name.startswith("script-src")) and sources != ["'none'"]:
            raise InvalidEvidenceReportError("html", "unsafe_csp")
    if not default_deny:
        raise InvalidEvidenceReportError("html", "missing_default_deny_csp")


def _check_css(css: str) -> None:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S).lower()
    # Escaped identifiers can conceal both the function and the URI scheme.
    if "\\" in css or "@import" in css or re.search(r"""url\s*\(\s*['"]?\s*(?:https?:|//)""", css):
        raise InvalidEvidenceReportError("html", "unsafe_css")


def _check_attribute(tag: str, name: str, value: str) -> None:
    if name.startswith("on"):
        raise InvalidEvidenceReportError("html", "event_handler")
    compact = "".join(value.lower().split())
    if any(token in compact for token in ("javascript:", "vbscript:", "data:text/html")):
        raise InvalidEvidenceReportError("html", "active_uri")
    if name == "style":
        _check_css(value)
    asset = name in {"src", "srcset", "poster", "background"} or (
        name in {"href", "xlink:href"} and tag in _ASSETS
    )
    targets = value.split(",") if name == "srcset" else [value]
    if asset and any("".join(url.lower().split()).replace("\\", "/").startswith(("http:", "https:", "//")) for url in targets):
        raise InvalidEvidenceReportError("html", "external_asset")


class _OfflineHTML(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.structure: list[str] = []
        self.metadata: set[str] = set()
        self.in_style = False

    def _meta(self, attrs: dict[str, str]) -> None:
        equiv = attrs.get("http-equiv", "").strip().lower()
        if equiv == "refresh":
            raise InvalidEvidenceReportError("html", "refresh")
        if self.structure != ["html", "head"]:
            return
        content = attrs.get("content", "").strip()
        if attrs.get("charset", "").strip():
            self.metadata.add("charset")
        if attrs.get("name", "").strip().lower() == "viewport" and content:
            self.metadata.add("viewport")
        if equiv == "content-security-policy":
            _check_csp(content)
            self.metadata.add("csp")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _FORBIDDEN:
            raise InvalidEvidenceReportError("html", "forbidden_tag")
        if tag in _STRUCTURE:
            self.structure.append(tag)
        values = {}
        for name, value in attrs:
            if name in values:
                raise InvalidEvidenceReportError("html", "duplicate_attribute")
            _check_attribute(tag, name, value or "")
            values[name] = value or ""
        if tag == "meta":
            self._meta(values)
        if tag == "style":
            self.in_style = True

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _STRUCTURE or tag == "style":
            raise InvalidEvidenceReportError("html", "self_closing_container")
        super().handle_startendtag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in _STRUCTURE:
            self.structure.append("/" + tag)
        if tag == "style":
            self.in_style = False

    def handle_data(self, data: str) -> None:
        if self.in_style:
            _check_css(data)


def _check_html(html: str) -> None:
    if _RAW_TAG.search(html):
        raise InvalidEvidenceReportError("html", "forbidden_tag")
    parser = _OfflineHTML()
    try:
        parser.feed(html)
        parser.close()
    except AssertionError as error:
        raise InvalidEvidenceReportError("html", "malformed_document") from error
    if tuple(parser.structure) != _STRUCTURE:
        raise InvalidEvidenceReportError("html", "incomplete_document")
    for key in ("charset", "viewport", "csp"):
        if key not in parser.metadata:
            raise InvalidEvidenceReportError("html", f"missing_{key}")


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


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
    except (ValueError, RecursionError) as error:
        raise InvalidEvidenceReportError(field, "invalid_json") from error
    if not isinstance(payload, dict) or set(payload) != {"markdown", "html", "sources", "limitations"}:
        raise InvalidEvidenceReportError(field, "expected_four_fields")
    return payload


def validate_evidence_report_document(document: dict[str, Any]) -> dict[str, Any]:
    payload = _payload(document)
    if not _nonempty(payload["markdown"]):
        raise InvalidEvidenceReportError("markdown", "expected_nonempty_string")
    html = payload["html"]
    if html != "":
        if not _nonempty(html):
            raise InvalidEvidenceReportError("html", "expected_document_or_empty_string")
        _check_html(html)
    sources = payload["sources"]
    if not isinstance(sources, list):
        raise InvalidEvidenceReportError("sources", "expected_list")
    for index, source in enumerate(sources):
        if not isinstance(source, dict) or set(source) != _SOURCE_FIELDS or not all(map(_nonempty, source.values())):
            raise InvalidEvidenceReportError(f"sources[{index}]", "expected_four_nonempty_strings")
    limitations = payload["limitations"]
    if not isinstance(limitations, list) or not all(map(_nonempty, limitations)):
        raise InvalidEvidenceReportError("limitations", "expected_nonempty_strings")
    return payload
