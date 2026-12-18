"""Validate report responses before accepting or replaying an Agent result."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from html.parser import HTMLParser
from typing import Any

from ergora.definitions.agents import MAX_RESULT_BYTES, SUMMARY_FIELDS, response_text
from ergora.definitions.graph_contracts import EVIDENCE_REPORT_CONTRACT
from ergora.identity import git_oid, nonblank_text, sha256
from ergora.storage.assets import parse_json

INVALID_EVIDENCE_REPORT = "invalid_evidence_report"
PROVENANCE_FIELDS = ("evidentiary_status", "resolved_sources", "unresolved_sources")
_FORBIDDEN = {"script", "iframe", "form", "object", "embed", "base"}
_RAW_TAG = re.compile(r"<\s*(?:script|iframe|form|object|embed|base)\b", re.I)
_ASSETS = {"link", "script", "style", "img", "image", "use", "source", "audio", "video", "track",
           "feimage", "iframe", "object", "embed"}
_STRUCTURE = ("html", "head", "/head", "body", "/body", "/html")
_SOURCE_FIELDS = {"id", "reference", "identity", "coverage"}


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


_CSP = {
    **dict.fromkeys(("default-src", "script-src", "script-src-elem", "script-src-attr", "object-src", "frame-src",
                     "child-src", "worker-src", "connect-src", "media-src", "base-uri", "form-action", "manifest-src",
                     "frame-ancestors", "navigate-to"), ("'none'",)),
    **dict.fromkeys(("style-src", "style-src-elem", "style-src-attr"), ("'none'", "'unsafe-inline'")),
    **dict.fromkeys(("img-src", "font-src"), ("'none'", "data:")),
}


def _check_csp(content: str) -> None:
    if not content.isascii():
        raise InvalidEvidenceReportError("html", "unsafe_csp")
    seen = set()
    for directive in content.lower().split(";"):
        parts = [token for token in re.split(r"[ \t\n\f\r]+", directive) if token]
        if not parts:
            continue
        name = parts[0]
        if name in seen or len(parts) != 2 or parts[1] not in _CSP.get(name, ()):
            raise InvalidEvidenceReportError("html", "unsafe_csp")
        seen.add(name)
    if "default-src" not in seen:
        raise InvalidEvidenceReportError("html", "missing_default_deny_csp")


def _compact(value: str) -> str:
    return re.sub(r"[\x00-\x20]+", "", value.lower()).replace("\\", "/")


_INLINE = re.compile(r"data:(?:image/(?:png|jpeg|webp|gif)|font/(?:woff2?|ttf|otf));")


def _safe_asset(value: str, *, css: bool = False) -> bool:
    target = _compact(value)
    if target.startswith("#"):
        return len(target) > 1
    return bool(_INLINE.match(target)) or (not css and target.startswith("data:image/jpg;"))


_SRCSET_CANDIDATE = re.compile(r"\s*((?:data:[^\s,]+,)?[^\s,]+)(?:\s+[^,]*)?(?:,|\Z)", re.I)


def _srcset_targets(value: str) -> list[str]:
    # Capture one URL token per candidate, including the comma after a data header.
    targets = []
    start = 0
    while start < len(value):
        match = _SRCSET_CANDIDATE.match(value, start)
        if not match or (_compact(match[1]).startswith("data:") and "," not in match[1]):
            raise InvalidEvidenceReportError("html", "external_asset")
        targets.append(match[1])
        start = match.end()
    return targets


_CSS_QUOTE_OR_COMMENT = re.compile(r"""'[^'\r\n\f]*'|"[^"\r\n\f]*"|/\*.*?\*/|['"]|/\*""", re.S)
_CSS_TOKEN = re.compile(r"""'[^']*'|"[^"]*"|@import|url\s*\(|image-set\s*\(|[(),]""", re.I)


def _without_css_comments(css: str) -> str:
    def replace(match: re.Match[str]) -> str:
        token = match[0]
        if token in {"/*", "'", '"'}:
            raise InvalidEvidenceReportError("html", "unsafe_css")
        return "" if token.startswith("/*") else token

    return _CSS_QUOTE_OR_COMMENT.sub(replace, css)


def _check_css_url(argument: str) -> None:
    target = argument.strip()
    if len(target) >= 2 and target[0] in {"'", '"'} and target[0] == target[-1]:
        target = target[1:-1]
    if not _safe_asset(target, css=True):
        raise InvalidEvidenceReportError("html", "unsafe_css")


_IMAGE_SOURCE = re.compile(r"""\s*(?:('[^']*'|"[^"]*")|url\s*\()""", re.I)


def _check_image_source(css: str, offset: int) -> None:
    source = _IMAGE_SOURCE.match(css, offset)
    if not source:
        raise InvalidEvidenceReportError("html", "unsafe_css")
    if source[1]:
        _check_css_url(source[1])


def _check_css(css: str) -> None:
    if "\\" in css:
        raise InvalidEvidenceReportError("html", "unsafe_css")
    css = _without_css_comments(css)
    # Nested url() calls are checked separately from direct image-set strings.
    stack: list[tuple[str, int]] = []
    for match in _CSS_TOKEN.finditer(css):
        part = match[0].lower()
        if part == "@import":
            raise InvalidEvidenceReportError("html", "unsafe_css")
        if part.endswith("("):
            function = part[:-1].strip()
            if function == "image-set":
                _check_image_source(css, match.end())
            stack.append((function, match.end()))
        elif part == "," and stack and stack[-1][0] == "image-set":
            _check_image_source(css, match.end())
        elif stack and part == ")":
            function, start = stack.pop()
            if function == "url":
                _check_css_url(css[start:match.start()])
    if stack:
        raise InvalidEvidenceReportError("html", "unsafe_css")


_SVG_URL_ATTRIBUTES = {
    "fill", "stroke", "filter", "clip-path", "mask", "marker-start", "marker-mid", "marker-end", "cursor",
}


def _check_attribute(tag: str, name: str, value: str) -> None:
    if name.startswith("on"):
        raise InvalidEvidenceReportError("html", "event_handler")
    if name == "ping":
        raise InvalidEvidenceReportError("html", "external_asset")
    compact = _compact(value)
    href = name in {"href", "xlink:href"}
    if any(token in compact for token in ("javascript:", "vbscript:", "data:text/html")) or (
        href and tag in {"a", "area"} and compact.startswith("data:")
    ):
        raise InvalidEvidenceReportError("html", "active_uri")
    if name == "style" or name in _SVG_URL_ATTRIBUTES:
        _check_css(value)
    if name in _SVG_URL_ATTRIBUTES and compact != value and ("url(" in compact or "image-set(" in compact):
        _check_css(compact)
    if name in {"srcset", "imagesrcset"}:
        targets = _srcset_targets(value)
    elif name in {"src", "poster", "background"} or (href and tag in _ASSETS):
        targets = [value]
    else:
        return
    if not targets or not all(map(_safe_asset, targets)):
        raise InvalidEvidenceReportError("html", "external_asset")


class _OfflineHTML(HTMLParser):
    def __init__(self, public_audience: bool) -> None:
        super().__init__()
        self.public_audience = public_audience
        self.structure: list[str] = []
        self.metadata: set[str] = set()
        self.foreign_depth = 0
        self.in_style = False
        self._text_chunks: list[str] = []

    def _flush_text(self) -> None:
        if self._text_chunks:
            text = "".join(self._text_chunks)
            self._text_chunks.clear()
            _check_text("html", text, self.public_audience)
            if self.in_style:
                _check_css(text)

    def _meta(self, attrs: dict[str, str]) -> None:
        raw_equiv = attrs.get("http-equiv", "").lower()
        if raw_equiv.strip() == "refresh":
            raise InvalidEvidenceReportError("html", "refresh")
        if self.structure != ["html", "head"]:
            return
        content = attrs.get("content", "")
        if attrs.get("charset", "").strip():
            self.metadata.add("charset")
        if attrs.get("name", "").strip().lower() == "viewport" and content.strip():
            self.metadata.add("viewport")
        if raw_equiv == "content-security-policy":
            _check_csp(content)
            self.metadata.add("csp")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._flush_text()
        if tag in {"svg", "math"}:
            self.foreign_depth += 1
        if tag == "style" and self.foreign_depth > 0:
            raise InvalidEvidenceReportError("html", "forbidden_foreign_style")
        if tag in _FORBIDDEN:
            raise InvalidEvidenceReportError("html", "forbidden_tag")
        if tag in _STRUCTURE:
            self.structure.append(tag)
        values = {}
        for name, value in attrs:
            if name in values:
                raise InvalidEvidenceReportError("html", "duplicate_attribute")
            attr_val = value or ""
            _check_text("html", attr_val, self.public_audience)
            _check_attribute(tag, name, attr_val)
            values[name] = attr_val
        if tag == "meta":
            self._meta(values)
        if tag == "style":
            self.in_style = True

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _STRUCTURE or tag == "style":
            raise InvalidEvidenceReportError("html", "self_closing_container")
        super().handle_startendtag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        self._flush_text()
        if tag in {"svg", "math"} and self.foreign_depth:
            self.foreign_depth -= 1
        if tag in _STRUCTURE:
            self.structure.append("/" + tag)
        if tag == "style":
            self.in_style = False

    def handle_data(self, data: str) -> None:
        self._text_chunks.append(data)

    def close(self) -> None:
        super().close()
        self._flush_text()


def _check_html(html: str, public_audience: bool) -> None:
    if _RAW_TAG.search(html):
        raise InvalidEvidenceReportError("html", "forbidden_tag")
    parser = _OfflineHTML(public_audience)
    try:
        parser.feed(html)
        parser.close()
    except AssertionError as error:
        raise InvalidEvidenceReportError("html", "malformed_document") from error
    if parser.in_style:
        raise InvalidEvidenceReportError("html", "unclosed_style")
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
    except json.JSONDecodeError as error:
        raise InvalidEvidenceReportError(field, "invalid_json", line=error.lineno, column=error.colno) from None
    except (ValueError, RecursionError):
        raise InvalidEvidenceReportError(field, "invalid_json") from None
    if not isinstance(payload, dict) or set(payload) != {"markdown", "html", "sources", "limitations"}:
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


def _check_sources(sources: Any, public: bool) -> None:
    if not isinstance(sources, list):
        raise InvalidEvidenceReportError("sources", "expected_list")
    for index, source in enumerate(sources):
        if not isinstance(source, dict) or set(source) != _SOURCE_FIELDS or not all(map(_nonempty, source.values())):
            raise InvalidEvidenceReportError(f"sources[{index}]", "expected_four_nonempty_strings")
        for key, value in source.items():
            _check_text(f"sources[{index}].{key}", value, public)


def validate_evidence_report_document(
    document: dict[str, Any], *, summary: str | None = None,
    extra_summaries: Iterable[str | tuple[str, str]] = (), public_audience: bool = False,
) -> dict[str, Any]:
    if isinstance(summary, str):
        _check_text("summary", summary, public_audience)
    for key in SUMMARY_FIELDS:
        value = document.get(key)
        if isinstance(value, str) and value:
            _check_text(key, value, public_audience)
    for item in extra_summaries:
        field, text = ("summary", item) if isinstance(item, str) else item
        _check_text(field, text, public_audience)
    payload = _payload(document)
    if not _nonempty(payload["markdown"]):
        raise InvalidEvidenceReportError("markdown", "expected_nonempty_string")
    _check_text("markdown", payload["markdown"], public_audience)
    html = payload["html"]
    if html != "":
        if not _nonempty(html):
            raise InvalidEvidenceReportError("html", "expected_document_or_empty_string")
        _check_text("html", html, public_audience)
        _check_html(html, public_audience)
    _check_sources(payload["sources"], public_audience)
    limitations = payload["limitations"]
    if not isinstance(limitations, list) or not all(map(_nonempty, limitations)):
        raise InvalidEvidenceReportError("limitations", "expected_nonempty_strings")
    for index, text in enumerate(limitations):
        _check_text(f"limitations[{index}]", text, public_audience)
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
    status = "verified_refs" if resolved and not unresolved else "unverified"
    return {"resolved_sources": resolved, "unresolved_sources": unresolved, "evidentiary_status": status}


def provenance(record: Mapping[str, Any]) -> dict[str, Any]:
    """Select only host-derived metadata, preserving the four-field model response."""
    if record.get("evidentiary_status") not in ("verified_refs", "unverified"):
        raise ValueError("Missing report provenance assessment")
    return {key: record[key] for key in PROVENANCE_FIELDS}
