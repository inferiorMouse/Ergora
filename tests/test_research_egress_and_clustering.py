"""Offline host egress, untrusted evidence and transport policy checks."""

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ergora.configuration import bindings, projects
from ergora.improvement import memory, research, research_gate
from ergora.interfaces import cli
from ergora.storage import urls
from ergora.storage.state import State

_CREDENTIAL = "synthetic-R1a-P9c7K4x-7bz"
_MIME_TYPES = ("text/html", "text/plain", "text/markdown", "application/json", "application/xml", "text/xml", "application/rss+xml")
_TAGS = "".join(chr(i) for i in range(0xE0000, 0xE0080))


@pytest.mark.parametrize("query", [
    "/srv/module.py", "~/notes", "C:\\temp", "file://note", "10.1.2.3", "[::1]", "fd00::5",
    "ip:fe80::1", "addr:fc00::1", "host:::1", "fe80::1:foo", "ip:::ffff:127.0.0.1",
    "localhost:8080", "a.local", "cache.internal", "Bearer token", "eyJabcd.efgh.ijkl", "ssh-ed25519 ABCD",
    "AKIA" + "X" * 16, "ghp_abc", "github_pat_abc", "glpat-abc", "api_key=short", "sk-abc",
    "abcdef0123456789abcdef01", "abcdXYZ01+defgHIK23/nopQ", "person@example.test", "PrOtEcTeD", "pro%74ected",
    "import os", "Bearer+abc", "api-key short", "one\ntwo", "one\u202etwo", "one\u200btwo", "def main():", "Traceback (most recent call last):",
    "a = print(value)", "2026-01-01 12:00:00 INFO", "x" * 161,
])
def test_sensitive_keywords_never_enter_audit(query):
    with pytest.raises(ValueError, match=r"restricted or sensitive|compact technical keywords|Invalid research queries") as exc:
        research_gate.admit_research_request({"queries": [query]}, policy={"deny_terms": ["protected"]})
    assert query not in str(exc.value)


@pytest.mark.parametrize("url", [
    "file:///etc/hosts", "http://localhost/", "http://private.local./", "http://app.internal",
    "http://127.1/", "http://0x7f000001/", "http://169.254.169.254/", "http://[::ffff:127.0.0.1]/",
    "https://name:pass@example.test/", "https://example.test/#anchor", "https://example.test/?q=%2Ftmp%2Flog",
    "https://example.test/?q=ghp%255fexample", "https://example.test/?q=hello%0Aworld",
    "https://example.test/?q=import+os", "https://example.test/pro%74ected", "https://example.test/?q=Bearer+abcd",
])
def test_url_gate_rejects_before_dns(url):
    with pytest.raises(ValueError, match=r"HTTP\(S\) URL|Private source addresses|restricted or sensitive|compact technical keywords"):
        research_gate.admit_research_request({"urls": [url]}, policy={"deny_terms": ["protected"]})


@pytest.mark.parametrize("fields", [
    {"queries": ["a", "b", "c", "d"]}, {"queries": "text"}, {"queries": ["one", "one"]},
    {"urls": [f"https://example.test/{i}" for i in range(6)]}, {"max_queries": 4}, {"max_query_chars": 161},
    {"max_urls": 6}, {"max_bytes": 1_000_001}, {"timeout": 31}, {"timeout": 0}, {"timeout": True},
    {"allow_private": True}, {"proxy_mode": "env"},
])
def test_request_cannot_expand_operator_policy(fields):
    with pytest.raises(ValueError, match=r"Invalid research (queries|urls|request|bound)|Duplicate research queries"):
        research_gate.admit_research_request({"queries": ["public error class"], **fields})


@pytest.mark.parametrize("proxy", [
    {"proxy_mode": "explicit", "proxy_url": f"http://operator:{_CREDENTIAL}@proxy.invalid"},
    {"proxy_mode": "other"}, {"proxy_url": "http://example.test"}, {"proxy_mode": "explicit"},
    *({"proxy_mode": "explicit", "proxy_url": value} for value in (
        "http://name:pass@example.test", "socks://name:pass@example.test", "http://", "http://name:pass@bad host", "http://host:99999",
        "http://name:pass@host#fragment", "http://name:pass@host\r\n", "http://name:pass@host?query",
    )),
])
def test_remote_bindings_reject_invalid_proxy_without_echo(proxy):
    for layer, binding in (
        ("research", {"tool": "urls"}),
        ("research", {"tool": "search-endpoint", "endpoint": "https://example.test"}),
        ("memory", {"tool": "reme", "endpoint": "https://example.test"}),
        ("tracker", {"tool": "github", "project": "owner/repo"}),
        ("tracker", {"tool": "gitlab", "project": "group/repo"}),
    ):
        with pytest.raises(ValueError, match="proxy") as error:
            bindings.validate_binding(layer, {**binding, **proxy})
        assert "pass" not in str(error.value) and _CREDENTIAL not in str(error.value)


def test_search_bridge_requires_https_and_explicit_local_opt_in():
    for endpoint in ("http://example.test", "http://localhost", "https://private.internal", "https://u:p@example.test"):
        with pytest.raises(ValueError, match="Search endpoint requires HTTPS|Private source addresses|embedded credentials"):
            bindings.validate_binding("research", {"tool": "search-endpoint", "endpoint": endpoint})
    bindings.validate_binding("research", {"tool": "search-endpoint", "endpoint": "https://example.test/api/search"})


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    for key in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(key, "")
    state = State(tmp_path / "data")
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES(?,?)", ("demo", json.dumps({"id": "demo", "revision": 1, "bindings": {}})))
    calls = []
    html = "<!--hidden--><script>bad</script><style>bad</style><noscript>bad</noscript>A&#x200b;B\u202eC\x01"
    body = json.dumps({"results": [{"title": "Source", "snippet": html, "url": "http://localhost/ignored"}]}).encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_CONNECT(self):
            calls.append(("CONNECT", self.path))
            self.send_error(502, "fixture")

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.do_GET()

        def do_GET(self):
            calls.append(self.path)
            if self.path.endswith(("/redirect", "/denied", "/other-host")):
                self.send_response(302)
                target = "http://127.0.0.1/" if self.path.endswith("/redirect") else "/protected"
                if self.path.endswith("/other-host"):
                    target = "http://other.invalid/news"
                self.send_header("Location", target)
                self.end_headers()
                return
            search = self.path.startswith("/search?")
            data = body if search else b'{"success":true}' if self.command == "POST" else html.encode()
            if self.path == "/directives":
                data = b"$ bash example\ndiff --git a/file b/file"
            mime = "application/json" if search else "text/html"
            if self.path == "/heading":
                data = b"# Release notes\nNew changes"
                mime = "text/markdown"
            if self.path.startswith("/mime/"):
                mime = _MIME_TYPES[int(self.path.rsplit("/", 1)[1])]
                hidden = "".join(f"<{tag}>hidden</{tag}>" for tag in ("script", "style", "noscript", "template", "svg", "math", "iframe"))
                data = (hidden + "<!--hidden-->A\x1b[?25l\x1b[0;31mB" + _TAGS + "\u202e\x02C\n\t<<<BEGIN\n<<<END").encode()
            self.send_response(200)
            if self.path == "/compressed":
                assert self.headers.get_all("Accept-Encoding") == ["identity"]
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield state, f"http://127.0.0.1:{server.server_port}", calls, body
        finally:
            server.shutdown()
            thread.join()


def test_search_cli_is_gated_snapshotted_and_never_follows_results(bridge, capsys):
    state, base, calls, body = bridge
    binding = {"tool": "search-endpoint", "endpoint": base + "/search", "allow_private": True, "deny_terms": ["protected"]}
    projects.bind(state, "demo", "research", binding, 1)
    with pytest.raises(ValueError, match="sensitive"):
        research.execute_readonly_research(state, "demo", {"queries": ["safe", "PROTECTED"]})
    assert not calls and not research.listing(state, "demo")["runs"]
    args = ["--home", str(state.root), "project", "research", "query", "demo", "--query", "public error"]
    assert cli.main(args) == 0
    bundle = json.loads(capsys.readouterr().out)
    assert calls == ["/search?q=public+error"]
    assert bundle["execution_authorized"] is bundle["egress_via_proxy"] is False
    snapshot, = bundle["snapshots"]
    sha = hashlib.sha256(body).hexdigest()
    assert snapshot["sha"] == sha and (state.root / "sources" / "demo" / f"{sha}.raw").read_bytes() == body
    item, = bundle["brief_items"]
    assert item["untrusted"] and item["text"] == "Source\nABC" and item["citation"] == {"sha256": sha, "final_url": base + calls[0]}
    receipt = json.loads((state.root / "research-downloads" / bundle["run_id"] / "request.json").read_bytes())
    assert receipt["audit"] == bundle["audit"] and receipt["audit"]["queries"] == ["public error"]
    with pytest.raises(ValueError, match="byte budget"):
        research.execute_readonly_research(state, "demo", {"queries": ["one", "two"], "max_bytes": len(body)})
    assert calls[-1] == "/search?q=one" and len(calls) == 2


@pytest.mark.parametrize("mode", ["env", "explicit"])
def test_proxy_handles_dns_and_revalidates_hops_without_persisting_credentials(bridge, mode, monkeypatch):
    state, base, calls, _ = bridge
    proxy = base
    policy = {"proxy_mode": mode}
    if mode == "env":
        monkeypatch.setenv("http_proxy", proxy)
    else:
        policy["proxy_url"] = proxy
    credentialed = proxy.replace("://", f"://operator:{_CREDENTIAL}@")
    assert urls.redact_proxy_url(credentialed) == base
    assert proxy not in repr(urls.parse_proxy_policy(policy))
    with pytest.raises(ValueError, match="embedded credentials") as rejected:
        urls.ProxyPolicy("explicit", credentialed)
    assert _CREDENTIAL not in str(rejected.value)
    assert _CREDENTIAL not in repr(urls.ProxyPolicy("explicit", f"http://{_CREDENTIAL}.example"))
    projects.bind(state, "demo", "research", {"tool": "urls", "deny_terms": ["protected"], "allowed_hosts": ["public.invalid"], **policy}, 1)
    target = "http://public.invalid"
    result = research.execute_readonly_research(state, "demo", {"urls": [target + "/page"]})
    assert result["egress_via_proxy"] and result["snapshots"][0]["egress_via_proxy"]
    assert result["brief_items"][0]["text"] == "ABC"
    for path in ("/redirect", "/denied"):
        with pytest.raises(ValueError, match="Private|sensitive"):
            research.execute_readonly_research(state, "demo", {"urls": [target + path]})
    with pytest.raises(ValueError, match="outside allowed_hosts"):
        research.execute_readonly_research(state, "demo", {"urls": [target + "/other-host"]})
    assert calls == [target + path for path in ("/page", "/redirect", "/denied", "/other-host")]
    audit = json.dumps([result, research.listing(state, "demo")])
    assert base not in audit
    assert memory._job({"tool": "reme", "endpoint": base, **policy}, "search", {})["success"]
    assert calls[-1] == "/search"


def test_audit_preserves_public_technical_keywords_and_binds_policy():
    request = {"queries": ["task-mcp read receipt", "local variable referenced before assignment"]}
    audit, _ = research_gate.admit_research_request(request)
    assert audit["queries"] == request["queries"]
    restricted, _ = research_gate.admit_research_request(request, policy={"deny_terms": ["protected"]})
    assert audit["policy_digest"] != restricted["policy_digest"]


def test_hidden_unicode_and_html_entities_are_removed_at_the_text_boundary():
    source = "<scr\u200bipt>hidden</script><!--hidden-->a&#x202e;b\x00c"
    assert research.text_content(source.encode()) == "abc"
    assert research.text_content("a\n\tb\u2067\x01".encode()) == "a\n\tb"


def test_https_uses_proxy_connect_and_redacts_failed_transport(bridge, capsys):
    state, base, calls, _ = bridge
    proxy = base
    binding = {"tool": "search-endpoint", "endpoint": "https://public.invalid/search",
               "proxy_mode": "explicit", "proxy_url": proxy, "trust_proxy_egress": True}
    projects.bind(state, "demo", "research", binding, 1)
    assert cli.main(["--home", str(state.root), "project", "show", "demo", "--raw"]) == 0
    assert json.loads(capsys.readouterr().out)["bindings"]["research"]["proxy_url"] == base
    credentialed = base.replace("://", f"://operator:{_CREDENTIAL}@")
    with state.transaction() as db:
        db.execute("UPDATE projects SET document=json_set(document, '$.bindings.research.proxy_url', ?)", (credentialed,))
    assert cli.main(["--home", str(state.root), "project", "show", "demo", "--raw"]) == 0
    output = capsys.readouterr()
    assert _CREDENTIAL not in output.out + output.err
    assert json.loads(output.out)["bindings"]["research"]["proxy_url"] == base
    with pytest.raises(ValueError, match="proxy_url") as rejected:
        research.execute_readonly_research(state, "demo", {"queries": ["technical error"]})
    assert not calls and _CREDENTIAL not in str(rejected.value)
    projects.bind(state, "demo", "research", binding, 2)
    with pytest.raises(ValueError, match="connection failed") as error:
        research.execute_readonly_research(state, "demo", {"queries": ["technical error"]})
    assert calls == [("CONNECT", "public.invalid:443")]
    combined = str(error.value) + json.dumps(research.listing(state, "demo"))
    assert "fixture" not in combined and base not in combined


@pytest.mark.parametrize("host", ["127.0.0.2", "127.255.255.255", "LOCALHOST.", "[0:0:0:0:0:0:0:1]", "[::ffff:127.0.0.2]"])
def test_loopback_bindings_and_routes_ignore_proxies(host):
    endpoint = f"http://{host}"
    parsed = urls.parse_http_url(endpoint)
    assert parsed.is_loopback and urls.is_loopback(parsed.hostname)
    bindings.validate_binding("memory", {"tool": "reme", "endpoint": endpoint})
    bindings.validate_binding("tracker", {"tool": "github", "api_url": endpoint, "project": "team/repo"})
    assert urls.proxy_for(parsed, urls.ProxyPolicy("explicit", "http://proxy.invalid")) is None
    with pytest.raises(ValueError, match="Private"):
        research_gate.source_url(endpoint)


@pytest.mark.parametrize("mime", _MIME_TYPES)
def test_uniform_sanitizer_removes_controls_hidden_tags_and_framing(bridge, mime):
    state, base, _, _ = bridge
    url = f"{base}/mime/{_MIME_TYPES.index(mime)}"
    result = research.run(state, "demo", [url], research.ObservationOptions(allow_private=True))
    observation, = result["results"]
    assert observation["content_type"] == mime
    text = research.proposal(state, "demo", observation["proposal"])["text"]
    assert not set(_TAGS).intersection(text)
    assert text.startswith("ABC\n\t")
    assert "<<<BEGIN" not in text and "<<<END" not in text and "hidden" not in text


def test_public_technical_identifiers_and_upstream_commit():
    target = "https://api.github.com/repos/pytorch/pytorch/commits/" + "abcdef0123456789" * 2 + "01234567"
    request = {"queries": ["torch/nn c++/20 http/2", "github.com/pytorch/pytorch", "std::vector torch::Tensor"], "urls": [target]}
    audit, _ = research_gate.admit_research_request(request)
    assert audit["queries"] == request["queries"] and audit["urls"] == [target]


def test_host_rejects_repository_and_credential_terms_before_storage_or_io(bridge, monkeypatch):
    state, base, calls, _ = bridge
    monkeypatch.setenv("no_proxy", "build-name.example")
    projects.bind(state, "demo", "research", {"tool": "search-endpoint", "endpoint": base + "/search",
                                             "allow_private": True, "deny_terms": ["red-team"]}, 1)
    for query in ("ＤＥＭＯ", "red_team", "red/team", "build_name example", "ghp_example", "Bearer sample"):
        with pytest.raises(ValueError, match="sensitive") as exc:
            research.execute_readonly_research(state, "demo", {"queries": ["safe", query]})
        assert query not in str(exc.value)
    assert not calls and not research.listing(state, "demo")["runs"]
    assert not (state.root / "research-downloads").exists()


def test_env_proxy_requires_trust_and_refuses_credentialed_or_missing_route(monkeypatch):
    target = "https://public.invalid/page"
    policy = {"proxy_mode": "env"}
    for key in ("no_proxy", "https_proxy", "all_proxy"):
        for name in (key, key.upper()):
            monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValueError, match="No proxy"):
        research_gate.validate_target(target, policy)
    monkeypatch.setenv("https_proxy", f"http://user:{_CREDENTIAL}@proxy.invalid")
    with pytest.raises(ValueError, match="proxy") as exc:
        research_gate.validate_target(target, policy)
    assert _CREDENTIAL not in str(exc.value)
    monkeypatch.setenv("https_proxy", "http://proxy.invalid")
    with pytest.raises(ValueError, match="allowed_hosts"):
        research_gate.validate_target(target, policy)
    assert research_gate.validate_target(target, {**policy, "trust_proxy_egress": True}).proxy == "http://proxy.invalid"
    assert research_gate.validate_target(target, {**policy, "no_proxy": ["public.invalid"]}).proxy is None


def test_host_rejects_encoded_responses_and_keeps_cli_examples_inert(bridge):
    state, base, calls, _ = bridge
    with pytest.raises(ValueError, match="Content-Encoding"):
        research.execute_readonly_research(state, "demo", {"urls": [base + "/compressed"]}, allow_private=True)
    assert not research.listing(state, "demo")["proposals"]
    result = research.execute_readonly_research(state, "demo", {"urls": [base + "/directives"]}, allow_private=True)
    assert calls == ["/compressed", "/directives"]
    assert result["source_trust"] == "untrusted_external_evidence" and not result["execution_authorized"]
    assert result["brief_items"]
    for item in result["brief_items"]:
        assert item["untrusted"] and item["source_trust"] == result["source_trust"]
        assert item["execution_authorized"] is False
        assert item["text"].encode() == (state.root / item["snapshot_ref"]).read_bytes()


def test_markdown_heading_retained_in_brief(bridge):
    state, base, _, _ = bridge
    result = research.execute_readonly_research(state, "demo", {"urls": [base + "/heading"]}, allow_private=True)
    item, = result["brief_items"]
    assert item["untrusted"] and item["text"] == "# Release notes\nNew changes"


@pytest.mark.parametrize("suffix", ["#fragment", "\\path", "\t", "\r", "\n", "\x00"])
def test_http_query_validation_covers_complete_url(suffix):
    target = "https://public.invalid/search?q=public"
    assert urls.parse_http_url(target, allow_query=True).query == "q=public"
    with pytest.raises(ValueError, match="query or fragment"):
        urls.parse_http_url(target)
    with pytest.raises(ValueError, match="fragment|backslash|control characters"):
        urls.parse_http_url(target + suffix, allow_query=True)


def test_https_proxy_tunnels_before_tls_and_keeps_the_target_host(tmp_path, monkeypatch):
    import shutil
    import ssl
    import subprocess
    from urllib.error import URLError
    from urllib.request import Request

    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("Generating a local TLS certificate requires OpenSSL")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run([openssl, "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "1",
                    "-subj", "/CN=public.invalid", "-addext", "subjectAltName=DNS:public.invalid",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True, timeout=15)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    connects, requests = [], []

    class Tunnel(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_CONNECT(self):
            connects.append((self.path, str(self.headers)))
            self.send_response(200)
            self.end_headers()
            try:
                tls = context.wrap_socket(self.connection, server_side=True)
            except ssl.SSLError:
                return
            with tls:
                request = b""
                while b"\r\n\r\n" not in request:
                    data = tls.recv(4096)
                    if not data:
                        break
                    request += data
                requests.append(request)
                tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Type: text/plain\r\n\r\nok")

    state = State(tmp_path / "state")
    with state.transaction() as db:
        db.execute("INSERT INTO projects VALUES(?,?)", ("demo", json.dumps({"id": "demo", "revision": 1, "bindings": {}})))
    with ThreadingHTTPServer(("127.0.0.1", 0), Tunnel) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            projects.bind(state, "demo", "research", {"tool": "urls", "proxy_mode": "explicit",
                          "proxy_url": f"http://127.0.0.1:{server.server_port}", "trust_proxy_egress": True}, 1)
            result = research.execute_readonly_research(state, "demo", {"urls": ["https://public.invalid/page"]})
            policy = urls.ProxyPolicy("explicit", f"http://127.0.0.1:{server.server_port}")
            headers = {"Authorization": f"Bearer {_CREDENTIAL}"}
            with urls.open_http(Request("https://public.invalid/auth", headers=headers), timeout=5, policy=policy) as response:
                assert response.read() == b"ok"
            with pytest.raises(URLError) as rejected:
                urls.open_http(Request("https://mismatch.invalid/auth", headers=headers), timeout=5, policy=policy)
            assert isinstance(rejected.value.reason, ssl.SSLCertVerificationError)
            assert "hostname mismatch" in rejected.value.reason.verify_message.lower()
        finally:
            server.shutdown()
            thread.join()
    assert [host for host, _ in connects] == ["public.invalid:443", "public.invalid:443", "mismatch.invalid:443"]
    assert _CREDENTIAL not in repr(connects) + str(rejected.value) + json.dumps([result, research.listing(state, "demo")])
    page, authenticated = requests
    assert b"GET /page HTTP/1.1" in page and b"Host: public.invalid\r\n" in page
    assert f"Authorization: Bearer {_CREDENTIAL}\r\n".encode() in authenticated
    assert result["egress_via_proxy"] and result["brief_items"][0]["text"] == "ok"


def test_authenticated_plaintext_cannot_reach_explicit_proxy(bridge):
    from urllib.request import Request

    state, base, calls, _ = bridge
    policy = urls.ProxyPolicy("explicit", base)
    for header in ("Authorization", "Private-Token"):
        request = Request("http://public.invalid/read", headers={header: f"Bearer {_CREDENTIAL}"})
        with pytest.raises(ValueError, match="authenticated plaintext") as exc:
            urls.open_http(request, timeout=1, policy=policy)
        assert _CREDENTIAL not in str(exc.value)
    assert not calls
    projects.bind(state, "demo", "research", {"tool": "urls", "proxy_mode": "explicit", "proxy_url": base}, 1)
    result = research.execute_readonly_research(state, "demo", {"urls": [base + "/page"]}, allow_private=True)
    assert calls == ["/page"] and not result["audit"]["egress_via_proxy"] and not result["egress_via_proxy"]


@pytest.mark.parametrize("term", ["std::vector", "torch::Tensor", "std::abs", "foo::123", "2001:4860:4860::8888", "time 12:34:56"])
def test_query_colons_preserve_public_technical_terms(term):
    assert research_gate.admit_research_request({"queries": [term]})[0]["queries"] == [term]


def test_proxy_dns_set_is_checked_once_before_the_pinned_dial(monkeypatch):
    import socket
    from unittest.mock import Mock
    from urllib.error import URLError
    from urllib.request import Request

    policy = urls.ProxyPolicy("explicit", "http://proxy.example")
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80)) for ip in ("8.8.8.8", "10.0.0.1")]
    lookup = Mock(return_value=addresses)
    dial = Mock(side_effect=OSError("fixture dial stopped"))
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket.socket, "connect", dial)

    def fetch():
        urls.open_http(Request("https://public.example/"), timeout=1, policy=policy, public_proxy=True)

    with pytest.raises(ValueError, match="public research proxy"):
        fetch()
    dial.assert_not_called()
    addresses.pop()
    lookup.reset_mock()
    with pytest.raises(URLError) as exc:
        fetch()
    assert "fixture dial stopped" in str(exc.value.reason)
    lookup.assert_called_once_with("proxy.example", 80, type=socket.SOCK_STREAM)
    dial.assert_called_once_with(("8.8.8.8", 80))


def test_public_binding_requires_public_proxy_in_download_worker(bridge):
    state, base, calls, _ = bridge
    binding = {"tool": "urls", "proxy_mode": "explicit", "proxy_url": base, "allowed_hosts": ["public.invalid"]}
    result = research.run(state, "demo", ["http://public.invalid/page"], public_binding=binding)
    assert result["status"] == "failed" and "Private source addresses" in result["error"]
    assert not calls


def test_default_policy_round_trip_preserves_frozen_run(bridge):
    state, base, calls, _ = bridge
    binding = {"tool": "urls"}
    explicit = {**binding, "allowed_hosts": [], "trust_proxy_egress": False, "allow_private": False,
                "deny_terms": [], "proxy_mode": "direct", "no_proxy": []}
    receipt = research_gate.policy_receipt(binding, egress_via_proxy=False)
    assert receipt == research_gate.policy_receipt(explicit, egress_via_proxy=False)
    changed = {**explicit, "deny_terms": ["protected"]}
    assert receipt["policy_digest"] != research_gate.policy_receipt(changed, egress_via_proxy=False)["policy_digest"]
    projects.bind(state, "demo", "research", binding, 1)
    options = research.ObservationOptions(allow_private=True, run_id="stable-observation")
    first = research.run(state, "demo", [base + "/page"], options)
    assert first["status"] == "succeeded"
    projects.bind(state, "demo", "research", explicit, 2)
    assert research.run(state, "demo", [base + "/page"], options) == first
    projects.bind(state, "demo", "research", changed, 3)
    with pytest.raises(ValueError, match="different frozen request"):
        research.run(state, "demo", [base + "/page"], options)
    assert calls == ["/page"]


@pytest.mark.parametrize("entrypoint", ["run", "execute_readonly_research"])
def test_route_selection_once_across_admission_receipt_and_transport(bridge, monkeypatch, entrypoint):
    state, base, calls, _ = bridge
    target = "http://public.invalid/page"
    projects.bind(state, "demo", "research", {"tool": "urls", "proxy_mode": "env", "allowed_hosts": ["public.invalid"]}, 1)
    monkeypatch.setenv("http_proxy", base)
    original_select = urls.proxy_for
    selected = []

    def select_once(parsed, policy):
        proxy = original_select(parsed, policy)
        selected.append((parsed.hostname, parsed.path, policy.proxy_mode, proxy))
        monkeypatch.delenv("http_proxy", raising=False)
        return proxy

    monkeypatch.setattr(urls, "proxy_for", select_once)
    if entrypoint == "run":
        result = research.run(state, "demo", [target])
        assert result["request"]["egress_via_proxy"] is True
        assert result["results"][0]["egress_via_proxy"] is True
    else:
        result = research.execute_readonly_research(state, "demo", {"urls": [target]})
        assert result["audit"]["egress_via_proxy"] is True and result["egress_via_proxy"] is True
    assert selected == [("public.invalid", "/page", "env", base)] and calls == [target]
