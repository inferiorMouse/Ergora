"""Offline host egress, untrusted evidence and transport policy checks."""

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ergora.autopilot import tool_nodes
from ergora.configuration import bindings, projects
from ergora.improvement import memory, research, research_gate
from ergora.interfaces import cli
from ergora.storage import urls
from ergora.storage.state import State


@pytest.mark.parametrize("query", [
    "/src/module.py", "~/notes", "C:\\temp", "file://note", "10.1.2.3", "[::1]", "fd00::5",
    "localhost:8080", "a.local", "cache.internal", "Bearer token", "eyJabcd.efgh.ijkl", "ssh-ed25519 ABCD",
    "AKIA" + "X" * 16, "ghp_abc", "github_pat_abc", "glpat-abc", "api_key=short", "sk-abc",
    "abcdef0123456789abcdef01", "abcdXYZ01+defgHIK23/nopQ", "person@example.test", "PrOtEcTeD", "pro%74ected",
    "import os", "Bearer+abc", "api-key short", "one\ntwo", "one\u202etwo", "one\u200btwo", "def main():", "Traceback (most recent call last):",
    "a = print(value)", "2026-01-01 12:00:00 INFO", "x" * 161,
])
def test_sensitive_keywords_never_enter_audit(query):
    with pytest.raises(ValueError) as error:
        research_gate.validate_research_request({"queries": [query]}, policy={"deny_terms": ["protected"]})
    assert query not in str(error.value)


@pytest.mark.parametrize("url", [
    "file:///etc/hosts", "http://localhost/", "http://private.local./", "http://app.internal",
    "http://127.1/", "http://0x7f000001/", "http://169.254.169.254/", "http://[::ffff:127.0.0.1]/",
    "https://name:pass@example.test/", "https://example.test/#anchor", "https://example.test/?q=%2Ftmp%2Flog",
    "https://example.test/?q=ghp%255fexample", "https://example.test/?q=hello%0Aworld",
    "https://example.test/?q=import+os", "https://example.test/pro%74ected", "https://example.test/?q=Bearer+abcd",
])
def test_url_gate_rejects_before_dns(url):
    with pytest.raises(ValueError):
        research_gate.validate_research_request({"urls": [url]}, policy={"deny_terms": ["protected"]})


@pytest.mark.parametrize("fields", [
    {"queries": ["a", "b", "c", "d"]}, {"queries": "text"}, {"queries": ["one", "one"]},
    {"urls": [f"https://example.test/{i}" for i in range(6)]}, {"max_queries": 4}, {"max_query_chars": 161},
    {"max_urls": 6}, {"max_bytes": 1_000_001}, {"timeout": 31}, {"timeout": 0}, {"timeout": True},
    {"allow_private": True}, {"proxy_mode": "env"},
])
def test_request_cannot_expand_operator_policy(fields):
    with pytest.raises(ValueError):
        research_gate.validate_research_request({"queries": ["public error class"], **fields})


@pytest.mark.parametrize("proxy", [
    {"proxy_mode": "other"}, {"proxy_url": "http://example.test"}, {"proxy_mode": "explicit"},
    *({"proxy_mode": "explicit", "proxy_url": value} for value in (
        "socks://name:pass@example.test", "http://", "http://name:pass@bad host", "http://host:99999",
        "http://name:pass@host#fragment", "http://name:pass@host\r\n", "http://name:pass@host?query",
    )),
])
def test_both_remote_bindings_reject_invalid_proxy_without_echo(proxy):
    for layer, binding in (("research", {"tool": "urls"}), ("memory", {"tool": "reme", "endpoint": "https://example.test"})):
        with pytest.raises(ValueError, match="proxy") as error:
            bindings.validate_binding(layer, {**binding, **proxy})
        assert "pass" not in str(error.value)


def test_search_bridge_requires_https_and_explicit_local_opt_in():
    for endpoint in ("http://example.test", "http://localhost", "https://private.internal", "https://u:p@example.test"):
        with pytest.raises(ValueError):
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
            if self.path.endswith(("/redirect", "/denied")):
                self.send_response(302)
                target = "http://127.0.0.1/" if self.path.endswith("/redirect") else "/protected"
                self.send_header("Location", target)
                self.end_headers()
                return
            search = self.path.startswith("/search?")
            data = body if search else b'{"success":true}' if self.command == "POST" else html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json" if search else "text/html")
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
    with pytest.raises(ValueError):
        tool_nodes.invoke_readonly(state, "demo", "research.readonly", {"queries": ["safe", "PROTECTED"]})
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
    assert item["untrusted"] and item["text"] == "Source\nABC" and item["citation"]["sha"] == sha
    receipt = json.loads((state.root / "research-downloads" / bundle["run_id"] / "request.json").read_bytes())
    assert receipt["audit"] == bundle["audit"] and receipt["audit"]["queries"] == ["public error"]
    with pytest.raises(ValueError, match="byte budget"):
        research.execute_readonly_research(state, "demo", {"queries": ["one", "two"], "max_bytes": len(body)})
    assert calls[-1] == "/search?q=one" and len(calls) == 2


@pytest.mark.parametrize("mode", ["env", "explicit"])
def test_proxy_handles_dns_and_revalidates_hops_without_persisting_credentials(bridge, mode, monkeypatch):
    state, base, calls, _ = bridge
    proxy = base.replace("://", "://reader:fixture@")
    policy = {"proxy_mode": mode}
    if mode == "env":
        monkeypatch.setenv("http_proxy", proxy)
    else:
        policy["proxy_url"] = proxy
    assert urls.redact_proxy_url(proxy) == base and "fixture" not in repr(urls.parse_proxy_policy(policy))
    projects.bind(state, "demo", "research", {"tool": "urls", "deny_terms": ["protected"], **policy}, 1)
    target = "http://public.invalid"
    result = research.execute_readonly_research(state, "demo", {"urls": [target + "/page"]})
    assert result["egress_via_proxy"] and result["snapshots"][0]["egress_via_proxy"]
    assert result["brief_items"][0]["text"] == "ABC"
    for path in ("/redirect", "/denied"):
        with pytest.raises(ValueError):
            research.execute_readonly_research(state, "demo", {"urls": [target + path]})
    assert calls == [target + path for path in ("/page", "/redirect", "/denied")]
    audit = json.dumps([result, research.listing(state, "demo")])
    assert "fixture" not in audit and base not in audit
    assert memory._job({"tool": "reme", "endpoint": base, **policy}, "search", {})["success"]
    assert calls[-1] == base + "/search"


def test_audit_preserves_public_technical_keywords_and_binds_policy():
    request = {"queries": ["task-mcp read receipt", "local variable referenced before assignment"]}
    audit = research_gate.validate_research_request(request)
    assert audit["queries"] == request["queries"]
    restricted = research_gate.validate_research_request(request, policy={"deny_terms": ["protected"]})
    assert audit["policy_digest"] != restricted["policy_digest"]


def test_hidden_unicode_and_html_entities_are_removed_at_the_text_boundary():
    source = "<scr\u200bipt>hidden</script><!--hidden-->a&#x202e;b\x00c"
    assert research.text_content(source.encode(), "text/html") == "abc"
    assert research.text_content("a\n\tb\u2067\x01".encode(), "text/plain") == "a\n\tb"


def test_https_uses_proxy_connect_and_redacts_failed_transport(bridge, capsys):
    state, base, calls, _ = bridge
    proxy = base.replace("://", "://reader:fixture@")
    binding = {"tool": "search-endpoint", "endpoint": "https://public.invalid/search",
               "proxy_mode": "explicit", "proxy_url": proxy}
    projects.bind(state, "demo", "research", binding, 1)
    assert cli.main(["--home", str(state.root), "project", "show", "demo"]) == 0
    assert json.loads(capsys.readouterr().out)["bindings"]["research"]["proxy_url"] == base
    with pytest.raises(ValueError, match="connection failed") as error:
        research.execute_readonly_research(state, "demo", {"queries": ["technical error"]})
    assert calls == [("CONNECT", "public.invalid:443")]
    assert "fixture" not in str(error.value) + json.dumps(research.listing(state, "demo"))
