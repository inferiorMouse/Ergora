"""Explicit local case lookup and append-only Markdown publication."""

import hashlib
import heapq
import json
import os
import re
import stat
import tempfile
import unicodedata
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ergora.improvement import memory
from ergora.improvement.case_markdown import CASE_ID, MAX_MARKDOWN_BYTES, MAX_REVISION, decode_markdown, validate_id
from ergora.improvement.memory import parse_expiry, validate_source
from ergora.storage.assets import (
    canonical_json_bytes,
    canonical_sha256,
    decode_utf8_prefix,
    fixed_file,
    is_link,
    publish_directory,
)
from ergora.storage.state import file_lock, now, resolve_home

DEFAULT_LIMIT = 5
MAX_RESULTS = 20
MAX_EXCERPT_BYTES = 512
MAX_DECISION_CARD_BYTES = 4_096
DECISION_CARD_FIELDS = ("scope", "refusal_conditions", "falsifier", "evidence_pointer", "revisit_trigger")
_CARD_HEADING_ALIASES: dict[str, tuple[str, ...]] = {
    "scope": ("scope", "applicability scope"),
    "refusal_conditions": ("refusal conditions", "refusal", "when not to apply", "do not apply when"),
    "falsifier": ("falsifier", "falsifying probe", "falsification", "falsification probe"),
    "evidence_pointer": ("evidence pointer", "evidence", "evidence pointers"),
    "revisit_trigger": ("revisit trigger", "revisit", "revisit conditions"),
}
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_LABEL_RE = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?([A-Za-z][A-Za-z0-9 _-]{1,40})(?:\*\*)?\s*:\s*(.+)$")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_REVISION = re.compile(r"[1-9][0-9]{0,8}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_WORDS = re.compile(r"[^\W_]+")
_FACTS = ("project", "technology", "environment", "version")
_APPLICABILITY_ORDER = {"matched": 0, "unknown": 1, "incompatible": 2}


@dataclass(frozen=True)
class _Case:
    metadata: dict
    markdown: str
    body: str
    sha256: str
    expiry: datetime | None

    def record(self, observed: datetime) -> dict:
        validity = "valid"
        if self.metadata["status"] == "withdrawn":
            validity = "withdrawn"
        elif self.expiry is not None and observed >= self.expiry:
            validity = "expired"
        return {**self.metadata, "sha256": self.sha256, "validity": validity}


def _text(value, label: str, limit: int) -> None:
    if (not isinstance(value, str) or not value.strip() or value.strip() != value
            or len(value.encode("utf-8")) > limit or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError(f"Shared case {label} requires a nonempty single line of at most {limit} UTF-8 bytes")


def _strings(items, label: str) -> None:
    if not isinstance(items, list) or len(items) > 16:
        raise ValueError(f"Shared case {label} requires an array of up to 16 strings")
    for item in items:
        _text(item, label, MAX_EXCERPT_BYTES)
    if len(set(items)) != len(items):
        raise ValueError(f"Shared case {label} requires unique entries")


def _require_regular(path: Path) -> os.stat_result:
    details = path.lstat()
    if not stat.S_ISREG(details.st_mode) or is_link(path) or details.st_nlink != 1:
        raise ValueError(f"Shared case library requires ordinary files without links: {path.name}")
    return details


def _read_markdown(path: Path) -> bytes:
    original = _require_regular(path)
    with fixed_file(path.parent, path.name, "Shared case Markdown") as (stream, current):
        if not os.path.samestat(original, current):
            raise ValueError("Shared case Markdown changed while opening")
        raw = stream.read(MAX_MARKDOWN_BYTES + 1)
    if len(raw) > MAX_MARKDOWN_BYTES:
        raise ValueError(f"Shared case Markdown exceeds {MAX_MARKDOWN_BYTES} UTF-8 bytes")
    return raw


def _validate_applicability(value) -> None:
    if (not isinstance(value, dict) or set(value) - {"project", "technology", "environment", "versions"}
            or not {"environment", "versions"} <= value.keys()
            or not {"project", "technology"} & value.keys()):
        raise ValueError("Shared case applicability requires project or technology, environment and versions")
    for field in ("project", "technology", "environment"):
        if field in value:
            _text(value[field], field, 128)
    _strings(value["versions"], "versions")
    if not value["versions"]:
        raise ValueError("Shared case applicability requires at least one exact version")


def _validate_sources(value) -> None:
    if not isinstance(value, list) or not 1 <= len(value) <= 8:
        raise ValueError("Shared case requires one to eight shareable source references")
    for source in value:
        validate_source(source)
        _text(source["uri"], "source URI", 2_048)
        _text(source["revision"], "source revision", 256)


def _parse(raw: bytes, sha256: str) -> _Case:
    record, markdown, body = decode_markdown(raw)
    if set(record) != {
        "id", "revision", "title", "aliases", "error_signatures", "applicability", "status", "sources", "expires_at",
    }:
        raise ValueError("Shared case front matter requires id, revision, title, aliases, error_signatures, "
                         "applicability, status, sources and expires_at")
    _text(record["title"], "title", 256)
    _strings(record["aliases"], "aliases")
    _strings(record["error_signatures"], "error signatures")
    if not (record["aliases"] or record["error_signatures"]):
        raise ValueError("Shared case requires an alias or error signature")
    _validate_applicability(record["applicability"])
    _validate_sources(record["sources"])
    if record["status"] not in ("verified", "unresolved", "withdrawn"):
        raise ValueError("Shared case status requires verified, unresolved or withdrawn")
    expiry = parse_expiry(record["expires_at"])
    card = memory.lesson_from_markdown(body, record["sources"][0])
    if card and (record["id"] != memory.lesson_id(card["repo_scope"]["project"], card)
                 or expiry is None or expiry > memory.lesson_deadline(card)):
        raise ValueError("Shared lesson identity or expiry differs from its original terminal time")
    return _Case(record, markdown, body, sha256, expiry)


def _directory(path: Path) -> bool:
    try:
        if is_link(path) or not path.is_dir():
            raise ValueError(f"Shared case library requires a real directory: {path.name}")
    except FileNotFoundError:
        return False
    return True


def _case_root(library: Path) -> Path:
    if library is None:
        raise ValueError("Select an existing local shared case directory with --library")
    root = Path(library).expanduser().absolute()
    if not _directory(root):
        raise ValueError("Select an existing local shared case directory with --library")
    return root / "cases"


def _current(directory: Path) -> _Case | None:
    if not _directory(directory):
        return None
    revision = max((int(path.name) for path in directory.iterdir() if _REVISION.fullmatch(path.name)), default=0)
    if revision == 0:
        return None
    return _revision(directory, revision)


def _revision(directory: Path, revision: int) -> _Case:
    selected = directory / str(revision)
    if not _directory(selected):
        raise ValueError("Shared case revision directory disappeared")
    raw = _read_markdown(selected / "case.md")
    case = _parse(raw, hashlib.sha256(raw).hexdigest())
    if (case.metadata["id"], case.metadata["revision"]) != (directory.name, revision):
        raise ValueError("Shared case Markdown ID or revision differs from its published directory")
    return case


def _normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _matching_facts(applicability: dict, facts: dict) -> dict:
    missing, mismatched = [], []
    for field in _FACTS:
        stored_key = "versions" if field == "version" else field
        if stored_key not in applicability:
            continue
        actual = facts.get(field)
        expected = applicability[stored_key]
        if actual is None:
            missing.append(field)
        elif (actual not in expected if field == "version" else _normalize(actual) != _normalize(expected)):
            mismatched.append(field)
    status = "incompatible" if mismatched else "unknown" if missing else "matched"
    return {"status": status, "missing": missing, "mismatched": mismatched}


def _rank(case: _Case, query: str, words: set[str]) -> tuple[int, str, str] | None:
    data = case.metadata
    if signature := next((value for value in data["error_signatures"] if _normalize(value) in query), None):
        return 0, "error_signature", signature
    lexical = None
    for field, values in (("title", (data["title"],)), ("alias", data["aliases"]),
                          ("error_signature", data["error_signatures"])):
        for value in values:
            normalized = _normalize(value)
            if query in normalized or normalized in query:
                return 1, field, value
            if lexical is None and words and words.issubset(_WORDS.findall(normalized)):
                lexical = 2, field, value
    if lexical is not None:
        return lexical
    for line in case.body.splitlines():
        normalized = _normalize(line)
        if query in normalized or (words and words.issubset(_WORDS.findall(normalized))):
            return 2, "body", line.strip()
    return None


def _excerpt(text: str, query: str, words: set[str]) -> tuple[str, bool]:
    if len(text.encode("utf-8")) <= MAX_EXCERPT_BYTES:
        return text, False
    # Search excerpts may normalize long lines. The exact reader returns the original bytes.
    normalized = _normalize(text)
    start = normalized.find(query)
    if start < 0:
        start = next((word.start() for word in _WORDS.finditer(normalized) if word.group() in words), 0)
    raw = normalized[max(0, start - 64):].encode("utf-8")
    return raw[:MAX_EXCERPT_BYTES].decode("utf-8", errors="ignore"), True


def _active_cases(cases: Path, observed: datetime):
    if not _directory(cases):
        return
    for path in cases.iterdir():
        if len(path.name) > 64 or CASE_ID.fullmatch(path.name) is None:
            continue
        validate_id(path.name)
        case = _current(path)
        if case is None:
            continue
        record = case.record(observed)
        if record["validity"] != "valid":
            continue
        yield case, record


def _candidates(cases: Path, query: str, observed: datetime, facts: dict):
    words = set(_WORDS.findall(query))
    for case, record in _active_cases(cases, observed):
        applicability = _matching_facts(record["applicability"], facts)
        rank = _rank(case, query, words)
        if rank is None:
            continue
        priority, field, text = rank
        excerpt, truncated = _excerpt(text, query, words)
        result = {**record, "applicability_match": applicability, "match": {
            "field": field, "excerpt": excerpt, "truncated": truncated}}
        yield (priority, _APPLICABILITY_ORDER[applicability["status"]], record["id"]), result


def _provided_facts(facts: dict | None) -> dict:
    if facts is None:
        return {}
    if not isinstance(facts, dict) or facts.keys() - set(_FACTS):
        raise ValueError("Shared case lookup supports project, technology, environment and version facts")
    for name, value in facts.items():
        _text(value, name, MAX_EXCERPT_BYTES if name == "version" else 128)
    return facts


def search(library: Path, query: str, *, limit: int = DEFAULT_LIMIT, facts: dict | None = None) -> dict:
    if not isinstance(query, str) or not query.strip() or len(query.encode("utf-8")) > 1_024:
        raise ValueError("Shared case query requires 1 to 1024 UTF-8 bytes of text")
    if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
        raise ValueError(f"Shared case limit requires an integer from 1 to {MAX_RESULTS}")
    observed_at = now()
    matches = _candidates(_case_root(library), _normalize(query), datetime.fromisoformat(observed_at),
                          _provided_facts(facts))
    results = [result for _, result in heapq.nsmallest(limit, matches, key=lambda item: item[0])]
    return {"scope": "shared", "observed_at": observed_at, "results": results}


_DIAGNOSTIC_NOISE = re.compile(
    r"\b(?:(?:local|global)[_ -]?)?(?:rank|pid)\s*(?:[_:=#-]\s*)?\d+\b"
    r"|\b(?:\d{4}[-/]\d\d[-/]\d\d[T ])?\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?\b"
    r"|\b0x[0-9a-f]+\b"
    r"|(?<![\w/])/(?:tmp|var/tmp|private/tmp|dev/shm)/[^\s'\"\]\[(),:]+(?::\d+)*",
    re.IGNORECASE,
)
_SIBLING_LIMIT = 3
_SIBLING_BYTES = 600
_STOPWORDS = frozenset({
    "about", "after", "again", "against", "also", "args", "been", "before", "being", "between", "both", "command",
    "could", "default", "does", "doing", "done", "down", "each", "else", "even", "every", "file", "files", "flag",
    "from", "have", "help", "here", "into", "just", "made", "make", "more", "most", "must", "need", "only",
    "option", "options", "other", "over", "path", "please", "same", "should", "some", "such", "than", "that",
    "their", "them", "then", "there", "these", "they", "this", "those", "through", "under", "until", "used",
    "using", "very", "want", "were", "what", "when", "where", "which", "while", "will", "with", "would", "your",
    "error", "exception", "failed", "fatal", "traceback", "warn", "warning",
})


def default_library_path(state_root: Path) -> Path:
    """Keep the user-wide library only for the platform's default state directory."""
    if "ERGORA_HOME" in os.environ or state_root != resolve_home():
        return state_root / "shared-cases"
    return Path.home() / ".ergora" / "shared-cases"


def normalize_diagnostic_signature(text: str) -> str:
    """Remove per-process context without splitting or lowercasing operative symbols."""
    stable = _DIAGNOSTIC_NOISE.sub(" ", unicodedata.normalize("NFKC", text))
    stable = re.sub(r"""[`'"‘’“”]""", "", stable)
    stable = re.sub(r"\[[\s,:-]*\]|\([\s,:-]*\)", " ", stable)
    return " ".join(stable.split()).strip(" .,:|-")


def _keywords(text: str) -> dict[str, str]:
    return {word.casefold(): word for word in re.findall(r"\w+", text) if not word.isdecimal()}


def _mechanism_keyword(word: str) -> bool:
    if "_" in word or any(char.isdigit() for char in word):
        return any(char.isalpha() for char in word)
    return len(word) >= 4 and word not in _STOPWORDS


def _sibling_candidates(library: Path, signatures: set[str], words: set[str], hardware: set[str],
                        project: str, case_id: str | None):
    for _, record in _active_cases(_case_root(library), datetime.fromisoformat(now())):
        facts = record["applicability"]
        if record["status"] != "verified":
            continue
        if record["id"] == case_id and (not project or _normalize(facts.get("project", "")) == project):
            continue
        diagnostics = [normalize_diagnostic_signature(item) for item in record["error_signatures"]]
        # Case authors record the stable diagnostic, while a worker often adds
        # a level, explanation or recovery advice on the same line.
        exact = [item for item in diagnostics if item and any(
            re.search(r"(?<!\w)" + re.escape(item.casefold()) + r"(?!\w)", line) for line in signatures)]
        terms = _keywords(" ".join([record["title"], *record["aliases"], facts.get("technology", ""), *diagnostics]))
        # Exact diagnostic matches can contain only short symbols or common words.
        common = words.intersection(terms)
        candidates = _keywords(" ".join(exact)).keys() or common
        if not candidates:
            continue
        environment = hardware.intersection(_keywords(facts["environment"]))
        rank = (not exact, -len(common), -len(environment), record["id"], record["revision"])
        keyword = min(candidates, key=lambda word: (word not in common, -len(word), word))
        yield rank, {"case_id": record["id"], "revision": record["revision"], "sha256": record["sha256"],
                     "uri": f"shared-case://{record['id']}/{record['revision']}", "keyword": terms[keyword],
                     "match": "error_signature" if exact else "mechanism"}


def sibling_resource_uri(item: dict) -> str:
    revision = item.get("revision")
    if type(revision) is not int or not 1 <= revision <= MAX_REVISION:
        raise ValueError("Invalid shared case revision")
    return f"advisory/shared-cases/{validate_id(item.get('case_id'))}/{revision}.md"


def _bounded_siblings(pointers: Iterable[dict], limit: int, max_bytes: int):
    if type(limit) is not int or type(max_bytes) is not int or min(limit, max_bytes) < 0:
        raise ValueError("Sibling count and byte budget must be nonnegative integers")
    remaining = min(max_bytes, _SIBLING_BYTES)
    count = min(limit, _SIBLING_LIMIT)
    if not count or not remaining:
        return
    for item in pointers:
        case_id, revision = validate_id(item["case_id"]), item["revision"]
        mounted = "handle" in item
        uri = sibling_resource_uri(item) if mounted else f"shared-case://{case_id}/{revision}"
        if (type(revision) is not int or not 1 <= revision <= MAX_REVISION or item["uri"] != uri
                or not memory.valid_digest(item["sha256"]) or not re.fullmatch(r"\w+", item["keyword"])):
            raise ValueError("Invalid pinned sibling pointer")
        # Keep the mounted line within the original selection's byte budget.
        target, caution = (f"read(path='{uri}')", "verify locally") if mounted else (uri, "check applicability and verify locally")
        line = f"[ADVISORY ONLY] {target} sha256={item['sha256']} {item['keyword']} ({caution})"
        size = len(line.encode("utf-8"))
        if size <= remaining:
            yield item, line
            remaining -= size + 1  # The next complete line needs a newline separator.
            count -= 1
            if not count:
                break


def sibling_pointers(library: Path, *, query_text: str = "", error_signatures: Iterable[str] = (),
                     hardware: str | None = None, exclude_project: str | None = None,
                     exclude_case_id: str | None = None,
                     limit: int = _SIBLING_LIMIT, max_bytes: int = _SIBLING_BYTES,
                     observation: dict | None = None) -> list[dict]:
    """Exclude only an identified case. A project by itself can contain many sibling investigations."""
    if isinstance(error_signatures, str):
        error_signatures = (error_signatures,)
    lines = (*query_text.splitlines(), *error_signatures)
    signatures = {normalize_diagnostic_signature(line).casefold() for line in lines}
    signatures.discard("")
    if not signatures:
        if observation is not None:
            observation.update(sibling_eligible_before_limit=0, sibling_offered=0, offered_pointers=[])
        return []
    words = {word for word in _keywords(" ".join(signatures)) if _mechanism_keyword(word)}
    words.update(symbol.casefold() for line in lines for symbol in re.findall(r"`(\w+)`", line))
    ranked_list = sorted(
        _sibling_candidates(library, signatures, words, set(_keywords(hardware or "")),
                            _normalize(exclude_project or ""), exclude_case_id),
        key=lambda pair: pair[0],
    )
    selected = (item for _, item in ranked_list)
    items = [item for item, _ in _bounded_siblings(selected, limit, max_bytes)]
    if observation is not None:
        observation.update(
            sibling_eligible_before_limit=len(ranked_list),
            sibling_offered=len(items),
            offered_pointers=[
                {
                    "kind": "shared_case",
                    "id": item["case_id"],
                    "revision": int(item["revision"]),
                    "sha256": item["sha256"],
                    "match_reason": item.get("match", "mechanism"),
                }
                for item in items
            ],
        )
    return items


def render_sibling_pointers(pointers: Iterable[dict], *, max_bytes: int = _SIBLING_BYTES) -> str:
    """Render complete, digest-pinned advisory lines without consulting the live library."""
    return "\n".join(line for _, line in _bounded_siblings(pointers, _SIBLING_LIMIT, max_bytes))


def _case_facts(scope: dict, card_scope: dict) -> dict:
    facts = scope["applicability"]
    dimension = "platform" if "platform" in card_scope["applicability"] else "workflow"
    return {"project": scope["project"], "technology": scope["repo_identity"],
            "environment": facts[dimension], "version": scope["commit"]}


def lesson_draft(document: dict, *, revision: int = 1) -> str:
    """Project a local revision into reviewable Markdown. Publication still requires its reviewed digest."""
    card = memory.lesson_from_markdown(document["text"], document["source"])
    if (card is None or document["status"] != "active" or not document.get("expires_at")
            or memory.lesson_id(document["project"], card) != document["id"]):
        raise ValueError("Select an active atomic lesson with its original source")
    scope = card["repo_scope"]
    facts = _case_facts(scope, scope)
    meta = {"id": document["id"], "revision": revision, "title": card["category"].replace("_", " "),
            "aliases": [card["category"]], "error_signatures": [card["error_signature"]] if "error_signature" in card else [],
            "applicability": {**{k: v for k, v in facts.items() if k != "version"}, "versions": [scope["commit"]]},
            "sources": [document["source"]], "expires_at": document["expires_at"], "status": "verified"}
    draft = "---\n" + json.dumps(meta, ensure_ascii=False, sort_keys=True) + "\n---\n" + document["text"]
    _parse(draft.encode(), hashlib.sha256(draft.encode()).hexdigest())
    return draft


def applicable_lesson_cards(library: Path, scope: dict, observed: datetime, *, backends: frozenset[str] = frozenset()):
    """Stream reviewed atomic projections into the combined local ranking, without a per-library top K."""
    for case, record in _active_cases(_case_root(library), observed):
        if record["status"] != "verified" or not record["expires_at"]:
            continue
        source = record["sources"][0]
        card = memory.lesson_from_markdown(case.body, source)
        if card is None or card["category"] not in record["aliases"] or not memory.lesson_applies(card["repo_scope"], scope, backends=backends):
            continue
        if _matching_facts(record["applicability"], _case_facts(scope, card["repo_scope"]))["status"] == "matched":
            yield card, record


def l0_pointer(record: dict, *, match_reason: str = "direct") -> dict:
    """Return a compact L0 shared-case pointer bound to exact revision and digest."""
    return {
        "case_id": record["id"],
        "revision": record["revision"],
        "digest": record["sha256"],
        "applicability": dict(record["applicability"]),
        "match_reason": match_reason,
    }


def _match_card_field(label: str) -> str | None:
    cleaned = " ".join(label.replace("_", " ").replace("-", " ").casefold().split())
    for field_name, aliases in _CARD_HEADING_ALIASES.items():
        if cleaned in aliases or any(cleaned.endswith("/ " + alias) or cleaned.startswith(alias + " /") for alias in aliases):
            return field_name
    return None


def _extract_card_sections(body: str) -> dict[str, str]:
    extracted: dict[str, list[str]] = {}
    current_field: str | None = None
    fence_char: str | None = None
    fence_len = 0
    for raw_line in body.splitlines():
        if fence_char is not None:
            leading_spaces = len(raw_line) - len(raw_line.lstrip(" "))
            rest = raw_line[leading_spaces:]
            # CommonMark §4.5: closing code fence may be indented at most 3 spaces (never a tab or 4+ spaces).
            if (
                leading_spaces <= 3
                and rest.startswith(fence_char * fence_len)
                and rest.strip(fence_char).strip(" \t") == ""
            ):
                fence_char = None
                fence_len = 0
            if current_field is not None:
                extracted[current_field].append(raw_line)
            continue
        if fence := _FENCE_OPEN_RE.match(raw_line):
            marker = fence.group(1)
            info = fence.group(2)
            # CommonMark §4.5: backtick info strings cannot contain backticks.
            if marker[0] != "`" or "`" not in info:
                fence_char = marker[0]
                fence_len = len(marker)
                if current_field is not None:
                    extracted[current_field].append(raw_line)
                continue
        if heading := _HEADING_RE.match(raw_line):
            current_field = _match_card_field(heading.group(1))
            if current_field is not None:
                extracted.setdefault(current_field, [])
            continue
        if current_field is not None:
            extracted[current_field].append(raw_line)
        elif label := _LABEL_RE.match(raw_line):
            matched = _match_card_field(label.group(1))
            if matched is not None and matched not in extracted:
                extracted[matched] = [label.group(2).strip()]
    return {
        key: "\n".join(lines).strip()
        for key, lines in extracted.items()
        if "\n".join(lines).strip()
    }


def _default_scope(metadata: dict) -> str:
    app = metadata["applicability"]
    parts = [f"{key}={app[key]}" for key in ("project", "technology", "environment") if key in app]
    parts.append("versions=" + ",".join(app["versions"]))
    return "; ".join(parts)


def _default_evidence_pointer(metadata: dict) -> str:
    return "; ".join(f"{src['uri']}@{src['revision']}" for src in metadata["sources"])


def _build_decision_card(case: _Case, *, max_bytes: int = MAX_DECISION_CARD_BYTES) -> dict:
    if type(max_bytes) is not int or not 512 <= max_bytes <= MAX_DECISION_CARD_BYTES:
        raise ValueError(f"Decision card byte budget must be an integer between 512 and {MAX_DECISION_CARD_BYTES}")
    sections = _extract_card_sections(case.body)
    fields: dict[str, str | None] = {
        "scope": sections.get("scope") or _default_scope(case.metadata),
        "refusal_conditions": sections.get("refusal_conditions"),
        "falsifier": sections.get("falsifier"),
        "evidence_pointer": sections.get("evidence_pointer") or _default_evidence_pointer(case.metadata),
        "revisit_trigger": sections.get("revisit_trigger"),
    }
    truncated = False

    def assemble(current_fields: dict[str, str | None], is_truncated: bool) -> dict:
        normalized: dict[str, str | None] = {
            name: (val if isinstance(val, str) and val.strip() else None)
            for name, val in current_fields.items()
        }
        missing = sorted(name for name in DECISION_CARD_FIELDS if not normalized[name])
        status = "complete" if not missing else "partial"
        digest_input = {
            "case_id": case.metadata["id"],
            "revision": case.metadata["revision"],
            "source_digest": case.sha256,
            "status": status,
            "missing_fields": missing,
            **normalized,
        }
        card = {
            "level": "L1",
            "case_id": case.metadata["id"],
            "revision": case.metadata["revision"],
            "source_digest": case.sha256,
            "card_digest": canonical_sha256(digest_input),
            "status": status,
            "missing_fields": missing,
            "truncated": is_truncated,
            "byte_length": 0,
            **normalized,
        }
        for _ in range(4):
            measured = len(canonical_json_bytes(card))
            if measured == card["byte_length"]:
                break
            card["byte_length"] = measured
        return card

    card = assemble(fields, truncated)
    while card["byte_length"] > max_bytes:
        longest_key = max(
            (k for k, v in fields.items() if isinstance(v, str) and len(v.encode("utf-8")) > 0),
            key=lambda k: len((fields[k] or "").encode("utf-8")),
            default=None,
        )
        if longest_key is None:
            raise ValueError(f"Decision card envelope exceeds {max_bytes} UTF-8 bytes")
        raw_val = (fields[longest_key] or "").encode("utf-8")
        overflow = card["byte_length"] - max_bytes
        if len(raw_val) <= 3:
            fields[longest_key] = None
        else:
            suffix = b"..."
            # Target strictly fewer bytes than raw_val so the loop always makes progress.
            cut = min(len(raw_val) - 1, max(0, len(raw_val) - overflow - len(suffix)))
            trimmed = decode_utf8_prefix(raw_val[:cut], allow_tail_trim=True) or ""
            candidate = trimmed.rstrip() + ("..." if cut > 0 and trimmed.rstrip() else "")
            if len(candidate.encode("utf-8")) >= len(raw_val):
                shorter = decode_utf8_prefix(raw_val[:max(0, len(raw_val) - 4)], allow_tail_trim=True) or ""
                candidate = shorter.rstrip()
            fields[longest_key] = candidate if candidate.strip() else None
        truncated = True
        card = assemble(fields, truncated)
    return card


def decision_card(markdown: str | bytes, *, max_bytes: int = MAX_DECISION_CARD_BYTES) -> dict:
    """Project a bounded L1 Decision Card (<= 4 KiB target) bound to full source Markdown digest."""
    raw = markdown.encode("utf-8") if isinstance(markdown, str) else bytes(markdown)
    case = _parse(raw, hashlib.sha256(raw).hexdigest())
    return _build_decision_card(case, max_bytes=max_bytes)


def show(library: Path, case_id: str, *, revision: int | None = None, sha256: str | None = None,
         facts: dict | None = None, include_card: bool = False) -> dict:
    if (revision is not None or sha256 is not None) and (
            type(revision) is not int or not 1 <= revision <= MAX_REVISION
            or not isinstance(sha256, str) or _SHA256.fullmatch(sha256) is None):
        raise ValueError("Exact shared case read requires both a positive --revision and a lowercase --sha256 digest")
    case_id = validate_id(case_id)
    cases = _case_root(library)
    case = _current(cases / case_id) if _directory(cases) else None
    if case is None:
        raise ValueError(f"Unknown shared case: {case_id}")
    observed_at = now()
    record = case.record(datetime.fromisoformat(observed_at))
    validity = record["validity"]
    if revision is not None:
        if validity != "valid":
            raise ValueError(f"Shared case {case_id} is {validity}; search again")
        if (record["revision"], record["sha256"]) != (revision, sha256):
            raise ValueError(f"Shared case {case_id} revision or digest changed; search again")
    record["applicability_match"] = _matching_facts(record["applicability"], _provided_facts(facts))
    result: dict = {"scope": "shared", "observed_at": observed_at, "record": record,
                    "markdown": case.markdown if validity == "valid" else None}
    if include_card:
        result["l0_pointer"] = l0_pointer(record)
        result["decision_card"] = _build_decision_card(case) if validity == "valid" else None
    return result


def _sync_directory(directory: Path) -> None:
    if os.name != "nt":
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def publication_lock(library: Path):
    """Keep a publisher from changing a current selection through first admission."""
    cases = _case_root(library)
    if not _directory(cases):
        raise ValueError("Shared case library has no published revisions")
    lock = cases / ".publish.lock"
    _require_regular(lock)
    return file_lock(lock)


def _check_lesson_revision(first: _Case, case: _Case) -> None:
    source, replacement = first.metadata["sources"][0], case.metadata["sources"][0]
    original = memory.lesson_from_markdown(first.body, source)
    corrected = memory.lesson_from_markdown(case.body, replacement)
    memory.validate_workspace_correction(original, corrected, source, replacement)


def publish(library: Path, draft: Path, expected_revision: int, *, sha256: str) -> dict:
    if type(expected_revision) is not int or not 0 <= expected_revision < MAX_REVISION:
        raise ValueError("Shared case expected revision must be zero for creation or the current revision")
    if not isinstance(sha256, str) or _SHA256.fullmatch(sha256) is None:
        raise ValueError("Shared case publication requires the reviewed Markdown SHA-256")
    cases = _case_root(library)
    raw = _read_markdown(draft)
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise ValueError("Reviewed shared case Markdown digest changed. Review the complete draft again.")
    case = _parse(raw, sha256)
    revision = case.metadata["revision"]
    if revision != expected_revision + 1:
        raise ValueError("Shared case draft revision must be one greater than --expected-revision")
    if not _directory(cases):
        cases.mkdir(mode=0o700, exist_ok=True)
        _directory(cases)
    directory = cases / case.metadata["id"]
    lock = cases / ".publish.lock"
    with suppress(FileNotFoundError):
        _require_regular(lock)
    with file_lock(lock):
        current = _current(directory)
        current_revision = current.metadata["revision"] if current else 0
        if current_revision != expected_revision:
            raise ValueError(f"Shared case revision changed; expected {expected_revision}, current {current_revision}")
        if current_revision == 0 and case.metadata["status"] == "withdrawn":
            raise ValueError("Shared case withdrawal requires a previously published revision")
        if current and case.metadata["status"] != "withdrawn":
            _check_lesson_revision(current if current_revision == 1 else _revision(directory, 1), case)
        directory.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".pending-", dir=directory) as temporary:
            staged = Path(temporary)
            with (staged / "case.md").open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            _sync_directory(staged)
            publish_directory(staged, directory / str(revision))
        for parent in (directory, cases, cases.parent):
            _sync_directory(parent)
    observed_at = now()
    return {"scope": "shared", "observed_at": observed_at, "record": case.record(datetime.fromisoformat(observed_at))}
