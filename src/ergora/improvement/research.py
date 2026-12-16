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
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import (
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
    proxy_bypass,
)

from ergora.configuration import catalog as components
from ergora.configuration.bindings import validate_binding
from ergora.improvement import research_gate
from ergora.storage import urls
from ergora.storage.assets import fsync_directory, read_raw, write_immutable_record
from ergora.storage.state import State, file_lock, now
from ergora.storage.urls import is_public_unicast_ip

URL_CONTROL_OR_WHITESPACE_RE = re.compile(r"[\s\x00-\x1f\x7f-\x9f]")
_INVALID_SOURCE_URL_MSG = "Source requires an HTTP(S) URL without credentials, control characters or fragment"


def _connect_pinned(addresses: list[tuple], timeout, source_address=None) -> socket.socket:
    last_error = None
    for family, socktype, proto, _, sockaddr in addresses:
        sock = None
        try:
            sock = socket.socket(family, socktype, proto)
            if timeout is not getattr(socket, "_GLOBAL_DEFAULT_TIMEOUT", None):
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as error:
            last_error = error
            if sock is not None:
                sock.close()
    if last_error is not None:
        raise last_error
    raise OSError("No validated address available for source connection")


def _resolve_target(url: str, allow_private: bool = False) -> list[tuple]:
    if not isinstance(url, str) or len(url) > 4096 or URL_CONTROL_OR_WHITESPACE_RE.search(url):
        raise ValueError(_INVALID_SOURCE_URL_MSG)
    parsed = urlsplit(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.fragment):
        raise ValueError(_INVALID_SOURCE_URL_MSG)
    addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    if not addresses:
        raise ValueError("Source host resolved to no addresses")
    if not allow_private and any(not isinstance(row[4][0], str) or not is_public_unicast_ip(row[4][0]) for row in addresses):
        raise ValueError("Private source addresses require explicit allow_private")
    return addresses


def pinned_opener(addresses: list[tuple], no_redirect: HTTPRedirectHandler, *, proxy_handler: ProxyHandler | None = None):
    """Connect to the caller's resolved addresses while retaining the request hostname for TLS."""
    class PinnedHTTPConnection(http.client.HTTPConnection):
        def connect(self):
            self.sock = _connect_pinned(addresses, self.timeout, getattr(self, "source_address", None))

    class PinnedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self):
            sock = _connect_pinned(addresses, self.timeout, getattr(self, "source_address", None))
            try:
                tunnel_host = getattr(self, "_tunnel_host", None)
                server_hostname = tunnel_host if tunnel_host else self.host
                self.sock = self._context.wrap_socket(sock, server_hostname=server_hostname)  # pyright: ignore[reportAttributeAccessIssue]
            except BaseException:
                sock.close()
                raise

    class PinnedHTTPHandler(HTTPHandler):
        def http_open(self, req):
            return self.do_open(PinnedHTTPConnection, req)

    class PinnedHTTPSHandler(HTTPSHandler):
        def https_open(self, req):
            return self.do_open(PinnedHTTPSConnection, req, context=getattr(self, "_context", None))

    active_proxy = urls.build_proxy_handler(urls.ProxyPolicy()) if proxy_handler is None else proxy_handler
    return build_opener(active_proxy, no_redirect, PinnedHTTPHandler(), PinnedHTTPSHandler())


@dataclass(frozen=True)
class _Transfer:
    url: str
    filename: Path
    max_bytes: int
    deadline: float
    policy: dict


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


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


def _opener(target, policy):
    private = policy.get("allow_private", False)
    if policy.get("readonly") or policy.get("deny_terms"):
        endpoint = policy.get("endpoint")
        if endpoint and urlsplit(target)[:2] != urlsplit(endpoint)[:2]:
            raise ValueError("Search redirect outside configured provider")
        research_gate.validate_target(target, policy, endpoint=target.partition("?")[0] == endpoint)
    proxy = urls.parse_proxy_policy(policy)
    if proxy.via_proxy:
        parsed = research_gate.source_url(target, allow_private=private)
        handler = urls.build_proxy_handler(proxy)
        # An unset environment proxy or NO_PROXY falls back to a pinned connection.
        if parsed.scheme in vars(handler)["proxies"] and not proxy_bypass(urlsplit(target).netloc):
            return build_opener(handler, _NoRedirect())
    return pinned_opener(_resolve_target(target, private), _NoRedirect())


def _save_response(response, transfer):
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
    for _ in range(6):
        opener = _opener(target, transfer.policy)
        try:
            response = opener.open(Request(target, headers={"User-Agent": "Ergora/0.1 source-observer"}), timeout=15)
        except HTTPError as error:
            error.close()
            if error.code not in (301, 302, 303, 307, 308):
                raise ValueError(f"Source returned HTTP {error.code}") from None
            location = error.headers.get("Location")
            if not location or URL_CONTROL_OR_WHITESPACE_RE.search(location):
                raise ValueError("Invalid redirect Location") from None
            target = urljoin(target, location)
            continue
        except TimeoutError:
            raise
        except (OSError, ValueError, http.client.HTTPException):
            raise ValueError("Source connection failed") from None
        with response:
            return _save_response(response, transfer)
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
        from ergora.runtime.windows_job import Job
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


def validate_url(url: str, allow_private: bool = False):
    _resolve_target(url, allow_private)


def validate_request(urls: list[str], max_bytes: int, timeout: int):
    if not 1 <= len(urls) <= 10 or len(set(urls)) != len(urls) or not 1 <= max_bytes <= 10_000_000 or not 1 <= timeout <= 300:
        raise ValueError("Require 1–10 unique URLs, 1–10000000 total bytes and 1–300 seconds")


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.parts.append(data.strip())


def text_content(raw: bytes, content_type: str) -> str:
    text = _visible(raw.decode("utf-8", errors="replace"))
    if "html" in content_type:
        parser = _Text()
        parser.feed(text)
        parser.close()
        text = "\n".join(parser.parts)
    return _visible(text)


def _visible(text):
    return "".join(ch for ch in text if ch in ("\n", "\t") or unicodedata.category(ch) not in ("Cf", "Cc", "Cs"))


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
    raw = _verified_snapshot(state, project_id, document["sha"], 10_000_000)
    return {**document, "text": text_content(raw, document["content_type"])}


def review(state: State, project_id: str, proposal_id: str, *decision: *tuple[str, int, str]) -> dict:
    status, expected_revision, reason = decision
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
            document = {"id": run_id, "project": project_id, "request": request, "started": now(),
                        "status": "running", "bytes": 0, "results": []}
            db.execute("INSERT INTO research_runs VALUES (?, ?, 0, ?)", (run_id, project_id, json.dumps(document)))
    return document


def _snapshot(state, project_id, partial):
    sha = hashlib.sha256(partial.read_bytes()).hexdigest()
    sources = state.root / "sources"
    destination = sources / project_id / f"{sha}.raw"
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial.replace(destination)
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

    def __init__(self, state, document, policy):
        self.state, self.document, self.policy = state, document, policy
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
        fetched = _download(_Transfer(url, partial, remaining, self.deadline, self.policy), self.check, self.progress)
        doc["inflight"]["finished"] = True
        self.checkpoint()
        self.check()
        sha = _snapshot(self.state, doc["project"], partial)
        self.check()
        doc.pop("inflight")
        observation = {"url": url, "final_url": fetched["final_url"], "sha": sha, "content_type": fetched["content_type"],
                       "observed": now(), "egress_via_proxy": self.request["egress_via_proxy"]}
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


def _execute(state, project_id, request, policy, run_id):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", run_id):
        raise ValueError("Invalid research run ID")
    locks = state.root / "locks"
    locks.mkdir(exist_ok=True)
    with file_lock(locks / f"research-{run_id}.lock", blocking=False):
        document = _start(state, project_id, run_id, request)
        if document["status"] == "running":
            _Session(state, document, policy).execute()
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


def run(state: State, project_id: str, urls: list[str], *args, **kwargs) -> dict:
    """Observe operator-selected URLs with positional or named ObservationOptions fields."""
    options = ObservationOptions(*args, **kwargs)
    binding = _binding(state, project_id)
    if binding["tool"] != "urls":
        raise ValueError("Research binding does not support URL observations")
    validate_request(urls, options.max_bytes, options.timeout)
    policy = {**binding, "allow_private": options.allow_private}
    if binding.get("deny_terms"):
        for target in urls:
            research_gate.validate_target(target, policy)
    request = {"urls": urls, "max_bytes": options.max_bytes, "timeout_seconds": options.timeout,
               "allow_private": options.allow_private, **research_gate.policy_receipt(policy)}
    return _execute(state, project_id, request, policy, options.run_id or uuid.uuid4().hex)


def _search_items(raw):
    """GET ?q=... returns a JSON results array with title and/or snippet strings."""
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("Malformed JSON search response") from None
    results = payload.get("results") if isinstance(payload, dict) else payload
    if not isinstance(results, list):
        raise ValueError("Search response requires a results array")
    items = []
    for result in results[:5]:
        if not isinstance(result, dict):
            raise ValueError("Expected a search result object")
        fields = [result.get(key, "") for key in ("title", "snippet")]
        if not all(isinstance(field, str) for field in fields) or not any(fields):
            raise ValueError("Search results require a title or snippet")
        items.append(text_content("\n".join(fields).encode("utf-8", "replace"), "text/html"))
    return items


def _verified_snapshot(state, project_id, sha, limit):
    raw = read_raw(state.root / "sources" / project_id / f"{sha}.raw", limit)
    if hashlib.sha256(raw).hexdigest() != sha:
        raise ValueError("Source snapshot changed")
    return raw


def _brief(state, project_id, observations, search):
    items = []
    for snapshot in observations:
        sha = snapshot["sha"]
        raw = _verified_snapshot(state, project_id, sha, 1_000_000)
        excerpts = _search_items(raw) if search else [text_content(raw, "text/html")]
        for text in excerpts:
            if text.strip():
                items.append({"untrusted": True, "text": text.strip()[:1024],
                              "citation": {"sha": sha, "url": snapshot["final_url"]}})
    return items[:10]


def execute_readonly_research(state: State, project_id: str, request: dict, *, allow_private=False) -> dict:
    """Admit the complete batch before recording it or starting any network children."""
    binding = _binding(state, project_id)
    private = allow_private or binding.get("allow_private", False)
    policy = {**binding, "readonly": True, "allow_private": private}
    audit = research_gate.validate_research_request(request, policy=policy)
    targets = audit["urls"]
    search = binding["tool"] == "search-endpoint"
    if search:
        targets = [binding["endpoint"] + "?" + urlencode({"q": query}) for query in audit["queries"]]
        for target in targets:
            research_gate.validate_target(target, policy, endpoint=True)
    run_id = uuid.uuid4().hex
    frozen = {"urls": targets, "timeout_seconds": audit["timeout"], "max_bytes": audit["max_bytes"],
              "allow_private": private, "egress_via_proxy": audit["egress_via_proxy"], "audit": audit}
    write_immutable_record(state.root / "research-downloads" / run_id / "request.json",
                           {"project": project_id, "id": run_id, **frozen})
    document = _execute(state, project_id, frozen, policy, run_id)
    if document["status"] != "succeeded":
        raise ValueError(document.get("error", "Research cancelled"))
    return {"execution_authorized": False, "egress_via_proxy": audit["egress_via_proxy"], "run_id": run_id,
            "audit": audit, "snapshots": document["results"],
            "brief_items": _brief(state, project_id, document["results"], search)}
