import contextlib
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

import ergora.configuration.projects as projects
import ergora.improvement.research as research
from ergora.storage import urls
from ergora.storage.state import State


@pytest.fixture
def source_project(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    state = State(tmp_path / "data")
    projects.create(state, "demo", repo)
    projects.create(state, "other", repo)
    source: dict = {"text": "<h1>Version one</h1><script>never execute this</script>"}
    started, release = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            source["requests"] = source.get("requests", 0) + 1
            if self.path == "/short-body":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"short")
                self.close_connection = True
                return
            if self.path == "/broken":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"A\r\nabc")
                self.wfile.flush()
                self.close_connection = True
                return
            if self.path == "/slow-headers":
                started.set()
                try:
                    self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                    index = 0
                    while not release.wait(timeout=.25):
                        self.wfile.write(f"X-Wait-{index}: 1\r\n".encode())
                        self.wfile.flush()
                        index += 1
                    self.wfile.write(b"Content-Type: text/plain\r\nContent-Length: 2\r\n\r\nok")
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if self.path == "/large-redirect":
                self.send_response(302)
                self.send_header("Location", "/tiny")
                self.send_header("Content-Length", "100000")
                self.end_headers()
                try:
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    release.wait()
                    self.wfile.write(b"x" * 99999)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/page")
                self.end_headers()
                return
            if self.path == "/tiny":
                source["redirect_followed_before_release"] = not release.is_set()
            body = ("x" * 1000 if self.path == "/big" else "ok" if self.path == "/tiny" else source["text"]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.path == "/slow":
                self.wfile.write(body[:1])
                self.wfile.flush()
                started.set()
                release.wait(timeout=5)
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(body[1:])
            else:
                self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield state, f"http://127.0.0.1:{server.server_port}", source, started, release
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join()


def test_sources_are_snapshotted_deduplicated_scoped_and_reviewed(source_project):
    state, base, source, _, _ = source_project
    initial = research.run(state, "demo", [base + "/page"], research.ObservationOptions(allow_private=True, run_id="first"))
    assert initial["status"] == "succeeded" and initial["results"][0]["changed"]
    assert research.run(state, "demo", [base + "/page"], research.ObservationOptions(allow_private=True, run_id="first")) == initial
    with pytest.raises(ValueError, match="different frozen request"):
        research.run(state, "demo", [base + "/big"], research.ObservationOptions(allow_private=True, run_id="first"))
    snapshot = state.root / "sources" / "demo" / (initial["results"][0]["sha"] + ".raw")
    published = snapshot.stat()
    unchanged = research.run(state, "demo", [base + "/page"], research.ObservationOptions(allow_private=True))
    assert not unchanged["results"][0]["changed"]
    assert os.path.samestat(published, snapshot.stat())
    source["text"] = "<p>Version two</p>"
    changed = research.run(state, "demo", [base + "/page"], research.ObservationOptions(allow_private=True))
    assert changed["results"][0]["sha"] != initial["results"][0]["sha"]
    pid = initial["results"][0]["proposal"]
    item = research.proposal(State(state.root), "demo", pid)
    assert "Version one" in item["text"] and "never execute" not in item["text"]
    assert research.listing(state, "other")["proposals"] == []
    with pytest.raises(ValueError, match="Unknown research proposal"):
        research.proposal(state, "other", pid)
    research.review(state, "demo", pid, research.ReviewDecision("reviewed", 1, "Checked against official release"))
    with pytest.raises(ValueError, match="revision changed"):
        research.review(state, "demo", pid, research.ReviewDecision("dismissed", 1, "stale"))
    (state.root / "sources" / "demo" / f"{item['sha']}.raw").write_text("tampered")
    with pytest.raises(ValueError, match="snapshot changed"):
        research.proposal(state, "demo", pid)


def test_url_and_byte_boundaries_fail_visibly(source_project):
    state, base, _, _, _ = source_project
    blocked = research.run(state, "demo", [base + "/page"])
    assert blocked["status"] == "failed" and "Private" in blocked["error"]
    oversized = research.run(state, "demo", [base + "/big"], research.ObservationOptions(max_bytes=10, allow_private=True))
    assert oversized["status"] == "failed" and "byte budget" in oversized["error"]
    assert oversized["bytes"] == 11
    assert research.listing(state, "demo")["proposals"] == []
    redirected = research.run(state, "demo", [base + "/redirect"], research.ObservationOptions(allow_private=True))
    assert redirected["status"] == "succeeded" and redirected["results"][0]["final_url"].endswith("/page")
    with pytest.raises(ValueError, match="HTTP"):
        research.run(state, "demo", ["file:///etc/passwd"])


def test_fetch_source_pins_validated_ip_without_second_dns_lookup(source_project, tmp_path, monkeypatch):
    import socket

    _, base, _, _, _ = source_project
    port = int(base.rsplit(":", 1)[1])
    lookups = []

    def fake_getaddrinfo(host, svc_port, *args, **kwargs):
        lookups.append((host, svc_port))
        if len(lookups) > 1:
            raise AssertionError("DNS must not be re-resolved after validation")
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port))]

    monkeypatch.setattr(research.socket, "getaddrinfo", fake_getaddrinfo)
    messages = []

    class FakeSender:
        def send(self, value):
            messages.append(value)

        def close(self):
            pass

    target_file = tmp_path / "pinned.raw"
    start_gate = threading.Event()
    start_gate.set()
    url = f"http://rebind.example:{port}/page"
    policy = {"allow_private": True}
    transfer = research._Transfer(url, target_file, 4096, time.monotonic() + 10, policy,
                                  research.research_gate.validate_target(url, policy))
    research._fetch_source(transfer, FakeSender(), os.getppid(), gate=start_gate)
    assert messages and messages[0]["status"] == "succeeded", messages
    assert lookups == [("rebind.example", port)]
    assert b"Version one" in target_file.read_bytes()


def test_cancellation_is_a_request_until_worker_acknowledges(source_project):
    state, base, _, started, release = source_project
    with ThreadPoolExecutor() as executor:
        future = executor.submit(research.run, state, "demo", [base + "/slow"], research.ObservationOptions(1000, 10, True, "cancel-test"))
        assert started.wait(timeout=3)
        requested = research.cancel(state, "demo", "cancel-test")
        assert requested["cancel_requested"] and requested["status"] == "running"
        release.set()
        result = future.result(timeout=5)
    assert result["status"] == "cancelled"
    assert research.get(State(state.root), "demo", "cancel-test")["status"] == "cancelled"


def test_protocol_failure_has_a_persisted_terminal_outcome(source_project):
    state, base, _, _, _ = source_project
    result = research.run(state, "demo", [base + "/broken"], research.ObservationOptions(allow_private=True))
    assert result["status"] == "failed" and result["finished"]
    assert research.get(State(state.root), "demo", result["id"])["status"] == "failed"
    short = research.run(state, "demo", [base + "/short-body"], research.ObservationOptions(allow_private=True))
    assert short["status"] == "failed" and "Incomplete source" in short["error"]
    assert short["bytes"] == 5 and not short["results"]


def test_wall_deadline_covers_response_headers(source_project, monkeypatch):
    state, base, _, started, release = source_project
    clock = SimpleNamespace(value=time.monotonic())
    # Only the controller's clock is fixed; spawned network children and the
    # outer test guard keep their real clocks. Wait for actual headers first.
    monkeypatch.setattr(research, "time", SimpleNamespace(monotonic=lambda: clock.value, time=time.time))
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            slow = executor.submit(research.run, state, "demo", [base + "/slow-headers"],
                                   research.ObservationOptions(timeout=30, allow_private=True))
            assert started.wait(timeout=10)
            clock.value += 30
            result = slow.result(timeout=10)
            assert result["status"] == "timed_out"
            assert result["elapsed_seconds"] == pytest.approx(30)
        finally:
            release.set()


def test_redirect_body_is_not_drained(source_project):
    state, base, source, _, release = source_project
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            # A draining client cannot reach /tiny while the redirect body is
            # withheld. Process startup and persistence need no speed threshold.
            redirected = executor.submit(research.run, state, "demo", [base + "/large-redirect"],
                                         research.ObservationOptions(max_bytes=10, timeout=10, allow_private=True)).result(timeout=15)
            assert redirected["status"] == "succeeded" and redirected["bytes"] == 2
            assert redirected["results"][0]["final_url"] == base + "/tiny"
            assert source["redirect_followed_before_release"] is True
        finally:
            release.set()


def test_cancellation_interrupts_response_headers(source_project):
    state, base, _, started, _ = source_project
    with ThreadPoolExecutor() as executor:
        future = executor.submit(research.run, state, "demo", [base + "/slow-headers"], research.ObservationOptions(1000, 10, True, "cancel-headers"))
        assert started.wait(timeout=3)
        requested_at = time.monotonic()
        research.cancel(state, "demo", "cancel-headers")
        assert future.result(timeout=2)["status"] == "cancelled"
        assert time.monotonic() - requested_at < 1


def test_controller_crash_before_body_retains_uncertain_time_budget(source_project):
    state, base, _, started, _ = source_project
    code = 'import ergora.improvement.research as research; from ergora.storage.state import State; import sys; research.run(State(sys.argv[1]),"demo",[sys.argv[2]],research.ObservationOptions(timeout=1,allow_private=True,run_id="header-crash"))'
    child = subprocess.Popen([sys.executable, "-c", code, str(state.root), base + "/slow-headers"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        assert started.wait(timeout=3)
    finally:
        child.kill()
        child.communicate(timeout=3)
    time.sleep(1.1)
    resumed = research.run(State(state.root), "demo", [base + "/slow-headers"], research.ObservationOptions(timeout=1, allow_private=True, run_id="header-crash"))
    assert resumed["status"] == "timed_out" and resumed["elapsed_seconds"] >= 1


def test_controller_crash_does_not_spend_unconfirmed_transfer_budget_twice(source_project):
    state, base, source, started, release = source_project
    code = 'import ergora.improvement.research as research; from ergora.storage.state import State; import sys; research.run(State(sys.argv[1]),"demo",[sys.argv[2]],research.ObservationOptions(max_bytes=100,timeout=10,allow_private=True,run_id="body-crash"))'
    child = subprocess.Popen([sys.executable, "-c", code, str(state.root), base + "/slow"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        assert started.wait(timeout=3)
    finally:
        child.kill()
        child.communicate(timeout=3)
    release.set()
    requests = source["requests"]
    resumed = research.run(State(state.root), "demo", [base + "/slow"], research.ObservationOptions(max_bytes=100, timeout=10, allow_private=True, run_id="body-crash"))
    assert resumed["status"] == "failed" and resumed["reserved_bytes"] > 0
    assert resumed["bytes"] + resumed["reserved_bytes"] >= 100
    assert source["requests"] == requests and not resumed["results"]


def test_snapshot_parent_sync_failure_keeps_the_previous_source_head(source_project, monkeypatch):
    state, base, source, _, _ = source_project
    url = base + "/page"
    first = research.run(state, "demo", [url], research.ObservationOptions(allow_private=True))
    assert first["status"] == "succeeded"
    source["text"] = "<p>Second observation</p>"
    original = research.fsync_directory

    def fail_source_parent(directory):
        if directory == state.root / "sources":
            raise OSError("Source parent sync failed")
        original(directory)

    monkeypatch.setattr(research, "fsync_directory", fail_source_parent)
    failed = research.run(state, "demo", [url], research.ObservationOptions(allow_private=True))
    assert failed["status"] == "failed" and failed["results"] == []
    with state.connect() as db:
        head = db.execute("SELECT sha FROM source_heads WHERE project=? AND url=?", ("demo", url)).fetchone()
        assert head[0] == first["results"][0]["sha"]
        assert db.execute("SELECT count(*) FROM source_snapshots").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM research_proposals").fetchone()[0] == 1


def test_pinned_https_handler_preserves_default_certificate_and_hostname_checks(monkeypatch):
    import ssl
    from urllib.request import HTTPSHandler, Request

    opener = urls.pinned_opener([])
    handler = next(item for item in vars(opener)["handlers"] if isinstance(item, HTTPSHandler))
    observed = []

    def inspect(connection_type, request, **options):
        connection = connection_type(request.host, **options)
        try:
            observed.append((connection.host, connection._context.verify_mode, connection._context.check_hostname))
        finally:
            connection.close()

    monkeypatch.setattr(handler, "do_open", inspect)
    handler.https_open(Request("https://example.test/resource"))
    assert observed == [("example.test", ssl.CERT_REQUIRED, True)]


def test_pinned_opener_disables_environment_proxies_by_default(source_project, monkeypatch):
    import socket
    from urllib.request import HTTPSHandler, ProxyHandler, Request

    _, base, _, _, _ = source_project
    port = int(base.rsplit(":", 1)[1])
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(key, "http://127.0.0.1:9")
    for key in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(key, "")

    captured_proxies: list[ProxyHandler] = []
    real_build_opener = urls.build_opener

    def spy_build_opener(*args):
        captured_proxies.extend(item for item in args if isinstance(item, ProxyHandler))
        return real_build_opener(*args)

    monkeypatch.setattr(urls, "build_opener", spy_build_opener)
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port))]
    opener = urls.pinned_opener(addresses)
    assert len(captured_proxies) == 1
    assert captured_proxies[0].proxies == {}  # pyright: ignore[reportAttributeAccessIssue]
    handlers = opener.handlers  # pyright: ignore[reportAttributeAccessIssue]
    handle_open = opener.handle_open  # pyright: ignore[reportAttributeAccessIssue]
    assert not any(isinstance(item, ProxyHandler) for item in handlers)
    assert not any(isinstance(item, ProxyHandler) for item in handle_open["http"])
    assert not any(isinstance(item, ProxyHandler) for item in handle_open["https"])

    with opener.open(Request(f"http://rebind.example:{port}/page"), timeout=5) as response:
        assert b"Version one" in response.read()

    https_handler = next(item for item in handlers if isinstance(item, HTTPSHandler))
    seen_https: list[tuple[str, str, str]] = []

    def fake_do_open(_connection_type, request, **_options):
        seen_https.append((request.host, request.type, request.selector))
        return SimpleNamespace(code=200, msg="OK", info=lambda: {})

    monkeypatch.setattr(https_handler, "do_open", fake_do_open)
    opener.open(Request("https://example.test/resource"), timeout=5)
    assert seen_https == [("example.test", "https", "/resource")]


def test_is_public_unicast_ip_and_resolve_target_reject_non_public_addresses(monkeypatch):
    import ipaddress
    import socket

    rejected = (
        "224.0.0.1",
        "ff02::1",
        "100.64.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "0.0.0.0",
        "::",
        "::ffff:127.0.0.1",
        "::ffff:224.0.0.1",
        "2002:7f00:0001::1",
        "2001:0000:4136:e378:8000:63bf:3fff:fdd2",
        "2001:0000:0808:0808:0000:ffff:80ff:fffe",
        "2001:0000:7f00:0001:0000:ffff:f7f7:f7f7",
        "64:ff9b::7f00:1",
        "64:ff9b:1::808:808",
        "fe80::1%eth0",
        "2606:2800:220:1:248:1893:25c8:1946%eth0",
        "fec0::1",
        "fec0:0:0:ffff::1",
        "feff::1",
        "feff:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
    )
    for addr in rejected:
        assert urls.is_public_unicast_ip(addr) is False, addr
        assert urls.is_public_unicast_ip(ipaddress.ip_address(addr)) is False, addr
        family = socket.AF_INET6 if ":" in addr else socket.AF_INET
        sockaddr = (addr, 443, 0, 0) if family == socket.AF_INET6 else (addr, 443)
        monkeypatch.setattr(
            research.socket,
            "getaddrinfo",
            lambda _h, _p, *, _f=family, _sa=sockaddr, **_kw: [(_f, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", _sa)],
        )
        with pytest.raises(ValueError, match="Private source addresses"):
            research._resolve_target("https://example.test/page")

    for invalid in ("", "not-an-ip", "8.8.8.8/24"):
        assert urls.is_public_unicast_ip(invalid) is False, invalid

    for allowed in ("8.8.8.8", "93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"):
        assert urls.is_public_unicast_ip(allowed) is True, allowed
        assert urls.is_public_unicast_ip(ipaddress.ip_address(allowed)) is True, allowed
        family = socket.AF_INET6 if ":" in allowed else socket.AF_INET
        sockaddr = (allowed, 443, 0, 0) if family == socket.AF_INET6 else (allowed, 443)
        expected = [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)]
        monkeypatch.setattr(research.socket, "getaddrinfo", lambda _h, _p, *, _res=expected, **_kw: _res)
        assert research._resolve_target("https://example.test/page") == expected


def test_resolve_target_rejects_ipv6_site_local_address(monkeypatch):
    import socket

    monkeypatch.setattr(
        research.socket,
        "getaddrinfo",
        lambda _h, _p, **_kw: [(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("fec0::1", 443, 0, 0))],
    )
    with pytest.raises(ValueError, match="Private source addresses require explicit allow_private"):
        research._resolve_target("https://example.test/page")


def test_resolve_target_rejects_control_characters_and_whitespace(monkeypatch):
    def forbid_dns(*_args, **_kwargs):
        pytest.fail("DNS must not be queried for URLs containing control characters or whitespace")

    monkeypatch.setattr(research.socket, "getaddrinfo", forbid_dns)
    for bad_url in (
        "https://example.test/path\r\nX-Inject: 1",
        "https://example.test/path\nnext",
        "https://example.test/path\tnext",
        "https://example.test/path with space",
        " https://example.test/path",
        "https://example.test/path\x00tail",
        "https://example.test/path\x7ftail",
        "https://example.test/path\x80tail",
        "https://example.test/path\x9ftail",
        "https://@example.test/path",
        "https://:@example.test/path",
    ):
        with pytest.raises(ValueError, match="control characters|embedded credentials"):
            research._resolve_target(bad_url)
    with pytest.raises(ValueError, match="control characters|embedded credentials"):
        research._resolve_target(None)  # type: ignore[arg-type]


def test_next_observation_rejects_an_incomplete_snapshot(source_project):
    state, base, _, _, _ = source_project
    first = research.run(state, "demo", [base + "/page"], research.ObservationOptions(allow_private=True))
    snapshot = state.root / "sources" / "demo" / (first["results"][0]["sha"] + ".raw")
    snapshot.write_bytes(b"part")
    observed = research.run(State(state.root), "demo", [base + "/page"], research.ObservationOptions(allow_private=True))
    assert observed["status"] == "failed" and "snapshot changed" in observed["error"]
    assert not observed["results"] and snapshot.read_bytes() == b"part"


def test_controller_crash_after_exclusive_snapshot_publication_can_resume(source_project):
    state, base, _, _, _ = source_project
    code = '''import os,sys
from pathlib import Path
import ergora.improvement.research as research
from ergora.storage.state import State
original=research.write_atomic_bytes
def crash_after_publish(path,data,*,exclusive):
 original(path,data,exclusive=exclusive)
 if path.suffix==".raw": os._exit(19)
research.write_atomic_bytes=crash_after_publish
research.run(State(Path(sys.argv[1])),"demo",[sys.argv[2]],research.ObservationOptions(allow_private=True,run_id="rename-crash"))
'''
    child = subprocess.run([sys.executable, "-c", code, str(state.root), base + "/page"], capture_output=True, text=True, timeout=10)
    assert child.returncode == 19, child.stderr
    assert research.get(state, "demo", "rename-crash")["status"] == "running"
    resumed = research.run(state, "demo", [base + "/page"], research.ObservationOptions(allow_private=True, run_id="rename-crash"))
    assert resumed["status"] == "succeeded"
    assert "Version one" in research.proposal(state, "demo", resumed["results"][0]["proposal"])["text"]


def test_project_identifiers_block_before_observation_but_preserve_public_commit_urls(source_project):
    from ergora.improvement import research_gate

    state, _, _, _, _ = source_project
    project = state.project("demo")
    repo = project["repo"]
    subprocess.run(["git", "-C", repo, "remote", "add", "origin", "https://github.com/team/example-source.git"],
                   capture_output=True, check=True)
    (state.root.parent / "repo" / "local_module.py").touch()
    policy = {"project_terms": research_gate.project_terms(project)}
    for term in ("example_source", "local module", "re-po", "demo"):
        with pytest.raises(ValueError, match="sensitive"):
            research_gate.admit_research_request({"queries": [term]}, policy=policy)
    target = "https://api.github.com/repos/pytorch/pytorch/commits/" + "abcdef1234" * 4
    request = {"queries": ["github.com/pytorch/pytorch"], "urls": [target]}
    assert research_gate.admit_research_request(request, policy=policy)[0]["urls"] == [target]


@pytest.mark.parametrize(("html", "expected"), [
    ("<table><tr><th>GPU</th><th>Time</th></tr><tr><td>H100</td><td>27</td></tr></table>", "GPU\nTime\nH100\n27"),
    ("<table><tr><th>GPU<th>Time<tr><td>H100<td>27", "GPU\nTime\nH100\n27"),
    ("<p>Use <code>--fast</code>, then <kbd>Ctrl+C</kbd>.</p><p>Done.</p>", "Use --fast, then Ctrl+C.\nDone."),
    ("<pre><code>$ tool -a  two &amp;&amp; echo &quot;ok&quot;\n\t--limit=2</code></pre>", '$ tool -a  two && echo "ok"\n\t--limit=2'),
    ("<pre>@@ -1 +1 @@\r\n- before\n+ after\n  context\n</pre>", "@@ -1 +1 @@\n- before\n+ after\n  context\n"),
    ("  context\n- if (x < y)\n+ if (x > y)\n", "  context\n- if (x < y)\n+ if (x > y)\n"),
    ("    if a && b\n", "    if a && b\n"),
    ("\n<html hidden><body>hidden</body></html>", ""),
    ("  <body hidden>hidden</body>", ""),
    ("  prefix<body hidden>hidden</body>", ""),
    ("<p>First<p>Second <code>--fast</code><br>Done", "First\nSecond --fast\nDone"),
    ("<p>Visible</p><script>unterminated", "Visible"),
    ("<p>&lt;&lt;&lt;BEGIN data&gt;&gt;&gt;</p>", "&lt;&lt;&lt;BEGIN data>>>"),
    ("<p>keep <span aria-hidden='false'>this</span></p>", "keep this"),
])
def test_technical_text_preserves_structure_and_whitespace(html, expected):
    assert research.text_content(html.encode()) == expected


@pytest.mark.parametrize("hidden", [
    "script", "style", "noscript", "template", "svg", "math", "iframe", "span hidden", "span hidden='false'",
    "span aria-hidden='true'", "span aria-hidden='TRUE'",
])
def test_technical_text_drops_hidden_subtrees(hidden):
    # HTML5 closes foreign content before a <b> token. Use actual foreign child elements.
    child = {"svg": "text", "math": "mi"}.get(hidden, "b")
    source = f"before<{hidden}><{child}>hidden</{child}> text</{hidden.split()[0]}>after"
    assert research.text_content(source.encode()) == "beforeafter"


def test_technical_text_limits_and_control_characters(monkeypatch):
    raw = b"\xef\xbb\xbf<pre>\xffx\x00y\rz&#x202e;\x1b[31m</pre>"
    monkeypatch.setattr(research, "_MAX_SOURCE_BYTES", len(raw))
    assert research.text_content(raw) == "\ufffdxy\nz"
    with pytest.raises(ValueError, match="byte budget"):
        research.text_content(raw + b"x")
