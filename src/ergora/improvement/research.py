"""Bounded source observations. Web content is evidence, never executable instructions."""

import ctypes
import hashlib
import http.client
import json
import multiprocessing
import os
import re
import signal
import socket
import sys
import time
import unicodedata
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request

from ergora.configuration import catalog as components
from ergora.configuration.bindings import validate_binding
from ergora.improvement import research_gate
from ergora.storage import urls
from ergora.storage.assets import fsync_directory, parse_json, read_raw, write_atomic_bytes, write_immutable_record
from ergora.storage.state import State, file_lock, now


def _resolve_target(url: str, allow_private: bool = False) -> list[tuple]:
    parsed = research_gate.source_url(url, allow_private=allow_private)
    addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    if not addresses:
        raise ValueError("Source host resolved to no addresses")
    if not allow_private and any(not isinstance(row[4][0], str) or not urls.is_public_unicast_ip(row[4][0]) for row in addresses):
        raise ValueError("Private source addresses require explicit allow_private")
    return addresses


@dataclass(frozen=True)
class _Batch:
    policy: dict
    routes: dict[str, urls.HttpRoute]


@dataclass(frozen=True)
class _Transfer:
    url: str
    filename: Path
    max_bytes: int
    deadline: float
    policy: dict
    route: urls.HttpRoute


def _bind_lifetime(deadline, controller_pid, gate):
    def expire(signum, frame):
        raise TimeoutError("Research time budget exhausted")

    if os.name == "nt":
        if not gate.wait(max(.001, deadline - time.monotonic())):
            raise TimeoutError("Research time budget exhausted before job assignment")
        return
    if sys.platform == "linux":
        prctl = ctypes.CDLL(None, use_errno=True).prctl
        prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
        prctl.restype = ctypes.c_int
        if prctl(1, signal.SIGKILL, 0, 0, 0):
            raise OSError(ctypes.get_errno(), "Cannot bind network child lifetime to controller")
        if os.getppid() != controller_pid:
            raise InterruptedError("Research controller exited")
    signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, max(.001, deadline - time.monotonic()))


def _redirect_route(target, policy):
    endpoint = policy.get("endpoint")
    route = research_gate.validate_target(target, policy, endpoint=bool(endpoint))
    if endpoint and urlsplit(target)[:2] != urlsplit(endpoint)[:2]:
        raise ValueError("Search redirect outside configured provider")
    return route


def _save_response(response, transfer):
    if any(value.strip().lower() != "identity" for value in response.headers.get_all("Content-Encoding", [])):
        raise ValueError("Unsupported source Content-Encoding")
    content_type = response.headers.get_content_type()
    if content_type not in ("text/html", "text/plain", "text/markdown", "application/json",
                            "application/xml", "text/xml", "application/rss+xml"):
        raise ValueError("Unsupported source content type")
    if transfer.policy.get("endpoint") and content_type != "application/json":
        raise ValueError("Expected JSON search results")
    size = 0
    with transfer.filename.open("wb") as output:
        while chunk := response.read1(min(65536, transfer.max_bytes - size + 1)):
            output.write(chunk)
            output.flush()
            size += len(chunk)
            if size > transfer.max_bytes:
                raise ValueError("Research byte budget exhausted")
        if response.length not in (None, 0):
            raise ValueError("Incomplete source response body")
        os.fsync(output.fileno())
    if transfer.policy.get("endpoint"):
        _search_items(transfer.filename.read_bytes())
    return {"status": "succeeded", "content_type": content_type, "final_url": response.url}


def _fetch(transfer):
    target = transfer.url
    proxied = False
    if transfer.policy.get("tool") == "urls":
        research_gate.check_observation_host(transfer.route.target, transfer.policy)
    for hop in range(6):
        route = _redirect_route(target, transfer.policy) if hop else transfer.route
        proxied |= route.proxy is not None
        request = Request(target, headers={"User-Agent": "Ergora/0.1 source-observer", "Accept-Encoding": "identity"})
        try:
            response = urls.open_http(request, timeout=15, policy=route,
                                      public_proxy=transfer.policy.get("public_proxy", False),
                                      resolve=lambda url=target: _resolve_target(url, transfer.policy.get("allow_private", False)))
        except HTTPError as error:
            error.close()
            if error.code not in (301, 302, 303, 307, 308):
                raise ValueError(f"Source returned HTTP {error.code}") from None
            location = error.headers.get("Location")
            if not location or urls.CONTROL_OR_SPACE_RE.search(location):
                raise ValueError("Invalid redirect Location") from None
            try:
                redirected = urljoin(target, location)
            except ValueError:
                raise ValueError("Invalid redirect Location") from None
            if urlsplit(target).scheme == "https" and urlsplit(redirected).scheme != "https":
                raise ValueError("Refused HTTPS downgrade") from None
            target = redirected
            continue
        except TimeoutError:
            raise
        except (OSError, http.client.HTTPException):
            raise ValueError("Source connection failed") from None
        with response:
            return {**_save_response(response, transfer), "egress_via_proxy": proxied}
    raise ValueError("Too many source redirects")


def _fetch_source(transfer: _Transfer, sender, controller_pid, gate=None):
    """A network-only child. Only controlled diagnostics cross the process boundary."""
    try:
        _bind_lifetime(transfer.deadline, controller_pid, gate)
        sender.send(_fetch(transfer))
    except Exception as error:
        message = str(error) if type(error) in (ValueError, TimeoutError) else "Source transfer failed"
        sender.send({"status": "failed", "error": message, "error_type": type(error).__name__})
    finally:
        if os.name != "nt":
            signal.setitimer(signal.ITIMER_REAL, 0)
        sender.close()


def _download(transfer, check, progress):
    context = multiprocessing.get_context("spawn")
    gate = context.Event() if os.name == "nt" else None
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_fetch_source, args=(transfer, sender, os.getpid(), gate), daemon=True)
    if os.name == "nt":
        from ergora.runtime.process.windows_job import Job
        lifetime = Job()
    else:
        lifetime = nullcontext()
    with lifetime as job:
        process.start()
        try:
            if job is not None:
                job.assign(process.pid)
                if gate is not None:
                    gate.set()
            while process.is_alive():
                progress()
                check()
                process.join(timeout=.05)
            progress()
            check()
            if not receiver.poll(.1):
                raise ValueError("Source fetch process ended without a result")
            try:
                result = receiver.recv()
            except EOFError as error:
                raise ValueError("Source fetch process ended without a result") from error
            if result["status"] != "succeeded":
                if result["error_type"] == "TimeoutError":
                    raise TimeoutError(result["error"])
                raise ValueError(result["error"])
            return result
        finally:
            sender.close()
            if process.is_alive():
                process.kill()
            process.join()
            progress()
            receiver.close()


_MAX_SOURCE_BYTES = 10_000_000


def validate_request(urls: list[str], max_bytes: int, timeout: int):
    if not 1 <= len(urls) <= 10 or len(set(urls)) != len(urls) or not 1 <= max_bytes <= _MAX_SOURCE_BYTES or not 1 <= timeout <= 300:
        raise ValueError("Require 1–10 unique URLs, 1–10000000 total bytes and 1–300 seconds")


_HIDDEN = "script, style, noscript, template, svg, math, iframe, [hidden]"
_CSI = re.compile(r"(?:\x1b\[|\x9b)[0-9;?]*[ -/]*[@-~]")
_BRIEF_CHARS = 8192
_BRIEF_ITEMS = 10
_PROVENANCE = {"source_trust": "untrusted_external_evidence", "execution_authorized": False}


def text_content(raw: bytes) -> str:
    """Extract inert text under the same controls regardless of the supplied MIME type."""
    if len(raw) > _MAX_SOURCE_BYTES:
        raise ValueError("Research byte budget exhausted")
    text = _visible(raw.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n"))
    if "<" in text or "&" in text:
        from justhtml import Decide, Drop, JustHTML

        def aria_hidden(node):
            return Decide.DROP if (node.attrs.get("aria-hidden") or "").strip().lower() == "true" else Decide.KEEP

        # HTML5 drops leading whitespace before the body. Preserve indentation for text-first
        # diffs and commands, but keep full document parsing so html/body can be hidden.
        content = text.lstrip(" \n\t")
        indent = "" if content.startswith("<") else text[:len(text) - len(content)]
        document = JustHTML(content, sanitize=False, transforms=[Drop(_HIDDEN), Decide("[aria-hidden]", aria_hidden)])
        text = _visible(document.to_text(separator="\n", strip=False, separator_blocks_only=True))
        if text:
            text = indent + text
    return re.sub(r"<<<(?=BEGIN|END)", "&lt;&lt;&lt;", text, flags=re.I)


def _visible(text):
    text = re.sub(r"[\U000e0000-\U000e007f]", "", text)
    visible = "".join(ch for ch in text if ch in ("\n", "\t", "\x1b", "\x9b")
                      or unicodedata.category(ch) not in ("Cf", "Cc", "Cs"))
    return _CSI.sub("", visible).replace("\x1b", "").replace("\x9b", "")


def get(state: State, project_id: str, run_id: str) -> dict:
    state.project(project_id)
    with state.connect() as db:
        row = db.execute("SELECT document FROM research_runs WHERE project=? AND id=?", (project_id, run_id)).fetchone()
    if row is None:
        raise ValueError("Unknown research run in this project")
    return json.loads(row[0])


def listing(state: State, project_id: str) -> dict:
    state.project(project_id)
    with state.connect() as db:
        return {"runs": [json.loads(row[0]) for row in db.execute("SELECT document FROM research_runs WHERE project=? ORDER BY rowid DESC", (project_id,))],
                "proposals": [json.loads(row[0]) for row in db.execute("SELECT document FROM research_proposals WHERE project=? ORDER BY rowid DESC", (project_id,))]}


def cancel(state: State, project_id: str, run_id: str) -> dict:
    document = get(state, project_id, run_id)
    with state.transaction() as db:
        db.execute("UPDATE research_runs SET cancel=1 WHERE project=? AND id=?", (project_id, run_id))
    return {"id": run_id, "cancel_requested": True, "status": document["status"]}


def proposal(state: State, project_id: str, proposal_id: str) -> dict:
    state.project(project_id)
    with state.connect() as db:
        row = db.execute("SELECT document FROM research_proposals WHERE project=? AND id=?", (project_id, proposal_id)).fetchone()
    if row is None:
        raise ValueError("Unknown research proposal in this project")
    document = json.loads(row[0])
    raw = _verified_snapshot(state, project_id, document["sha"], _MAX_SOURCE_BYTES)
    return {**document, "text": text_content(raw)}


@dataclass(frozen=True)
class ReviewDecision:
    status: str
    expected_revision: int
    reason: str


def review(state: State, project_id: str, proposal_id: str, decision: ReviewDecision) -> dict:
    status, expected_revision, reason = decision.status, decision.expected_revision, decision.reason
    if status not in ("reviewed", "dismissed") or not reason.strip():
        raise ValueError("Choose reviewed/dismissed and provide a reason")
    with state.transaction() as db:
        row = db.execute("SELECT document FROM research_proposals WHERE project=? AND id=?", (project_id, proposal_id)).fetchone()
        if row is None:
            raise ValueError("Unknown research proposal in this project")
        document = json.loads(row[0])
        if document["revision"] != expected_revision:
            raise ValueError("Proposal revision changed; reload before saving")
        document.update(status=status, revision=expected_revision + 1, reason=reason, reviewed=now())
        db.execute("UPDATE research_proposals SET document=? WHERE id=?", (json.dumps(document), proposal_id))
    return document


def _start(state, project_id, run_id, request):
    with state.transaction() as db:
        row = db.execute("SELECT project,document FROM research_runs WHERE id=?", (run_id,)).fetchone()
        if row:
            document = json.loads(row["document"])
            if row["project"] != project_id or document["request"] != request:
                raise ValueError("Research ID already belongs to a different frozen request")
        else:
            document = {**_PROVENANCE, "id": run_id, "project": project_id, "request": request, "started": now(),
                        "status": "running", "bytes": 0, "results": []}
            db.execute("INSERT INTO research_runs VALUES (?, ?, 0, ?)", (run_id, project_id, json.dumps(document)))
    return document


def _snapshot(state, project_id, partial):
    raw = read_raw(partial, _MAX_SOURCE_BYTES)
    sha = hashlib.sha256(raw).hexdigest()
    sources = state.root / "sources"
    destination = sources / project_id / f"{sha}.raw"
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        write_atomic_bytes(destination, raw, exclusive=True)
    except FileExistsError:
        _verified_snapshot(state, project_id, sha, _MAX_SOURCE_BYTES)
    partial.unlink()
    for directory in (destination.parent, sources, state.root):
        fsync_directory(directory)
    return sha


def _record(state, project_id, run_id, observation):
    url, sha = observation["url"], observation["sha"]
    proposal_id = uuid.uuid5(uuid.NAMESPACE_URL, f"{project_id}/{run_id}/{url}/{sha}").hex
    with state.transaction() as db:
        previous = db.execute("SELECT sha FROM source_heads WHERE project=? AND url=?", (project_id, url)).fetchone()
        previous_sha = previous[0] if previous else None
        existing = db.execute("SELECT document FROM research_proposals WHERE id=?", (proposal_id,)).fetchone()
        changed = previous_sha != sha or existing is not None
        db.execute("INSERT OR IGNORE INTO source_snapshots VALUES (?, ?, ?, ?)", (project_id, url, sha, json.dumps(observation)))
        db.execute("INSERT OR REPLACE INTO source_heads VALUES (?, ?, ?)", (project_id, url, sha))
        if changed:
            proposal_doc = {**observation, "id": proposal_id, "project": project_id, "run": run_id,
                            "previous_sha": previous_sha, "status": "pending", "revision": 1}
            db.execute("INSERT OR IGNORE INTO research_proposals VALUES (?, ?, ?)", (proposal_id, project_id, json.dumps(proposal_doc)))
    return {**observation, "changed": changed, "proposal": proposal_id if changed else None}


class _Session:
    """One controller lifetime and its nonrenewable transfer and wall allowances."""

    def __init__(self, state, document, batch: _Batch):
        self.state, self.document, self.batch = state, document, batch
        self.run_id = document["id"]
        self.folder = state.root / "research-downloads" / self.run_id
        self.folder.mkdir(parents=True, exist_ok=True)
        self.request = document["request"]
        self.last_checkpoint = time.monotonic()
        elapsed = document.get("elapsed_seconds", 0.0)
        timeout = self.request["timeout_seconds"]
        if document.get("inflight") and document.get("checkpoint_epoch"):
            # A crashed controller cannot prove when its network child stopped.
            elapsed += min(max(0, time.time() - document["checkpoint_epoch"]), max(0, timeout - elapsed))
        self.deadline = self.last_checkpoint + timeout - elapsed

    def checkpoint(self):
        doc = self.document
        self.last_checkpoint = time.monotonic()
        doc["elapsed_seconds"] = self.request["timeout_seconds"] + self.last_checkpoint - self.deadline
        doc["checkpoint_epoch"] = time.time()
        with self.state.transaction() as db:
            db.execute("UPDATE research_runs SET document=? WHERE id=?", (json.dumps(doc), self.run_id))

    def check(self):
        with self.state.connect() as db:
            cancelled = db.execute("SELECT cancel FROM research_runs WHERE id=?", (self.run_id,)).fetchone()[0]
        if cancelled:
            raise InterruptedError("Research cancellation acknowledged")
        if time.monotonic() >= self.deadline:
            raise TimeoutError("Research time budget exhausted")

    def progress(self):
        inflight = self.document["inflight"]
        part = self.folder / inflight["filename"]
        size = part.stat().st_size if part.exists() else 0
        delta = max(0, size - inflight["counted"])
        self.document["bytes"] += delta
        inflight["counted"] += delta
        if delta or time.monotonic() - self.last_checkpoint >= 1:
            self.checkpoint()

    def recover(self):
        doc = self.document
        if doc.get("inflight"):
            self.progress()
            if not doc.pop("inflight").get("finished"):
                # File size alone cannot prove how much the interrupted child read.
                doc["reserved_bytes"] = max(0, self.request["max_bytes"] - doc["bytes"])
            self.checkpoint()

    def observe(self, url):
        self.check()
        doc = self.document
        doc["active_url"] = url
        remaining = self.request["max_bytes"] - doc["bytes"] - doc.get("reserved_bytes", 0)
        if remaining <= 0:
            raise ValueError("Research byte budget exhausted (including unconfirmed interrupted transfers)")
        partial = self.folder / (uuid.uuid4().hex + ".part")
        doc["inflight"] = {"filename": partial.name, "counted": 0}
        self.checkpoint()
        transfer = _Transfer(url, partial, remaining, self.deadline, self.batch.policy, self.batch.routes[url])
        fetched = _download(transfer, self.check, self.progress)
        doc["inflight"]["finished"] = True
        self.checkpoint()
        self.check()
        sha = _snapshot(self.state, doc["project"], partial)
        self.check()
        doc.pop("inflight")
        observation = {**_PROVENANCE, "url": url, "final_url": fetched["final_url"], "sha": sha,
                       "snapshot_ref": f"sources/{doc['project']}/{sha}.raw", "content_type": fetched["content_type"],
                       "observed": now(), "egress_via_proxy": fetched["egress_via_proxy"]}
        doc["results"].append(_record(self.state, doc["project"], self.run_id, observation))
        self.checkpoint()

    def execute(self):
        doc = self.document
        self.recover()
        completed = {result["url"] for result in doc["results"]}
        try:
            for url in self.request["urls"]:
                if url not in completed:
                    self.observe(url)
            self.check()
            doc["status"] = "succeeded"
            doc.pop("active_url", None)
        except (KeyboardInterrupt, InterruptedError):
            doc["status"] = "cancelled"
        except TimeoutError as error:
            doc.update(status="timed_out", error=str(error))
        except (ValueError, OSError) as error:
            doc.update(status="failed", error=str(error))
        doc["finished"] = now()
        self.checkpoint()


def _execute(state, project_id, request, batch: _Batch, run_id):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", run_id):
        raise ValueError("Invalid research run ID")
    locks = state.root / "locks"
    locks.mkdir(exist_ok=True)
    with file_lock(locks / f"research-{run_id}.lock", blocking=False):
        document = _start(state, project_id, run_id, request)
        if document["status"] == "running":
            _Session(state, document, batch).execute()
    return document


def _binding(state, project_id):
    binding = components.resolve_binding(state.project(project_id), "research")["binding"]
    validate_binding("research", binding)
    return binding


@dataclass(frozen=True)
class ObservationOptions:
    max_bytes: int = 1_000_000
    timeout: int = 30
    allow_private: bool = False
    run_id: str | None = None


def run(state: State, project_id: str, urls: list[str], options: ObservationOptions | None = None,
        *, public_binding: dict | None = None) -> dict:
    """Use the exact binding admitted by the HTTP server throughout the transfer."""
    options = options or ObservationOptions()
    binding = _binding(state, project_id) if public_binding is None else public_binding
    if public_binding is not None:
        validate_binding("research", binding)
    if binding["tool"] != "urls":
        raise ValueError("Research binding does not support URL observations")
    validate_request(urls, options.max_bytes, options.timeout)
    private = options.allow_private or binding.get("allow_private", False)
    policy = {**binding, "allow_private": private, "public_proxy": public_binding is not None}
    routes = {target: research_gate.validate_observation(target, policy) for target in urls}
    receipt = research_gate.policy_receipt(policy, egress_via_proxy=any(r.proxy for r in routes.values()))
    request = {"urls": urls, "max_bytes": options.max_bytes, "timeout_seconds": options.timeout,
               "allow_private": private, **receipt}
    return _execute(state, project_id, request, _Batch(policy, routes), options.run_id or uuid.uuid4().hex)


def _search_items(raw):
    """Result URLs are inert citations, never new transfer targets."""
    try:
        payload = parse_json(raw.decode("utf-8-sig"), "Search response", finite=True, bounded=True)
    except (ValueError, RecursionError):
        raise ValueError("Malformed JSON search response") from None
    results = payload.get("results") if isinstance(payload, dict) else payload
    if not isinstance(results, list):
        raise ValueError("Search response requires a results array")
    items = []
    for result in results:
        if not isinstance(result, dict):
            raise ValueError("Expected a search result object")
        fields = [result.get(key, "") for key in ("title", "snippet")]
        if not all(isinstance(field, str) for field in fields) or not any(fields):
            raise ValueError("Search results require a title or snippet")
        url = result.get("url")
        if url is not None:
            # A result link does not inherit the authority of its search provider.
            if (not isinstance(url, str) or len(url) > 4096 or _visible(url) != url
                    or urls.CONTROL_OR_SPACE_RE.search(url) or "\\" in url):
                raise ValueError("Invalid search result URL")
            urls.parse_http_url(url.split("#", 1)[0], allow_trailing_dot=True, allow_query=True)
        items.append({"text": text_content("\n".join(fields).encode("utf-8", "replace")),
                      "result_url": url, "evidence_kind": "search_snippet"})
    return items


def _verified_snapshot(state, project_id, sha, limit):
    raw = read_raw(state.root / "sources" / project_id / f"{sha}.raw", limit)
    if hashlib.sha256(raw).hexdigest() != sha:
        raise ValueError("Source snapshot changed")
    return raw


def _brief(state, project_id, observations, search):
    items = []
    count = 0
    for snapshot in observations:
        sha = snapshot["sha"]
        raw = _verified_snapshot(state, project_id, sha, 1_000_000)
        excerpts = _search_items(raw) if search else [{"text": text_content(raw), "evidence_kind": "primary_source_fetch"}]
        for excerpt in excerpts:
            text = excerpt["text"]
            if not text.strip():
                continue
            count += 1
            if len(items) < _BRIEF_ITEMS:
                items.append({**_PROVENANCE, **excerpt, "untrusted": True, "text": text[:_BRIEF_CHARS],
                              "truncated": len(text) > _BRIEF_CHARS, "source_chars": len(text),
                              "snapshot_ref": snapshot["snapshot_ref"],
                              "citation": {"sha256": sha, "final_url": snapshot["final_url"]}})
    return {"brief_items": items, "omitted_items": count - len(items),
            "truncated": count > len(items) or any(item["truncated"] for item in items)}


def execute_readonly_research(state: State, project_id: str, request: dict, *, allow_private: bool = False,
                              public_only: bool = False, hidden_identifiers: tuple[str, ...] = (),
                              wall_seconds: int | None = None) -> dict:
    """Resolve council policy on the host. Evidence cannot relax it or authorize follow-up requests."""
    binding = _binding(state, project_id)
    if type(public_only) is not bool or type(allow_private) is not bool or (public_only and allow_private):
        raise ValueError("Conflicting or invalid public-only research policy")
    if not isinstance(hidden_identifiers, tuple | list):
        raise ValueError("Expected a list of hidden identifiers")
    private = not public_only and (allow_private or binding.get("allow_private", False))
    policy = {**binding, "allow_private": private, "public_only": public_only,
              "deny_terms": [*binding.get("deny_terms", []), *hidden_identifiers],
              "project_terms": research_gate.project_terms(state.project(project_id))}
    audit, routes = research_gate.admit_research_request(request, policy=policy, wall_seconds=wall_seconds)
    search = binding["tool"] == "search-endpoint"
    run_id = uuid.uuid4().hex
    frozen = {"urls": list(routes), "timeout_seconds": audit["timeout"], "max_bytes": audit["max_bytes"],
              "allow_private": private, "public_only": public_only, "egress_via_proxy": audit["egress_via_proxy"], "audit": audit}
    write_immutable_record(state.root / "research-downloads" / run_id / "request.json",
                           {"project": project_id, "id": run_id, **frozen})
    document = _execute(state, project_id, frozen, _Batch(policy, routes), run_id)
    if document["status"] != "succeeded":
        raise ValueError(document.get("error", "Research cancelled"))
    return _research_brief(state, project_id, document, search)


def _research_brief(state, project_id, document, search):
    request = document["request"]
    return {**_PROVENANCE, "run_id": document["id"], "public_only": request["public_only"],
            "egress_via_proxy": any(item["egress_via_proxy"] for item in document["results"]),
            "audit": request["audit"], "snapshots": document["results"],
            **_brief(state, project_id, document["results"], search)}


def replay_public_brief(state: State, project_id: str, run_id: str) -> dict:
    """Verify the public-only observation and derive its excerpts offline from the original bytes."""
    document = get(state, project_id, run_id)
    request = document["request"]
    if (document["status"] != "succeeded" or document["project"] != project_id or document["id"] != run_id
            or request.get("public_only") is not True or request.get("allow_private") is not False
            or [row["url"] for row in document["results"]] != request["urls"]):
        raise ValueError("Council requires a successful public-only research observation")
    return _research_brief(state, project_id, document, bool(request["audit"]["queries"]))
