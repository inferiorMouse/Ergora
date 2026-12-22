"""Exercise the read-only issue/PR tracker HTTP seam, identity validation, and doctor checks."""

import hashlib
import json

import pytest
from fixtures.issues_support import bind, configure_remote, native

import ergora.configuration.bindings as bindings
import ergora.configuration.projects as projects
import ergora.issues.backends as issue_backends
import ergora.issues.identity as issue_identity
import ergora.issues.remote_readonly as remote_readonly
import ergora.operations.tools as tools
from ergora.configuration import validation as contracts
from ergora.identity import canonical_sha256


@pytest.mark.parametrize("provider,auth_header,auth_value,path", [
    ("github", "Authorization", "Bearer fixture-token", "/repos/team/repo/issues/7"),
    ("gitlab", "Private-Token", "fixture-token", "/api/v4/projects/team%2Fsub%2Frepo/issues/7"),
])
def test_complete_native_identity_and_context_are_read_without_writes(source, monkeypatch, provider, auth_header, auth_value, path):
    monkeypatch.setenv("ERGORA_FIXTURE_ISSUE_TOKEN", "fixture-token")
    monkeypatch.setenv("http_proxy", source.url)
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("NO_PROXY", "")
    binding = bind(source, provider, token_env="ERGORA_FIXTURE_ISSUE_TOKEN")  # noqa: S106
    backend = issue_backends.for_binding(binding)
    body = "权限与Skill不受工单文本修改。" * 8000
    document = native(provider, body)
    source.raw = json.dumps(document, ensure_ascii=False).encode()
    observed = backend.read("7", authenticated=True)
    assert observed["issue"]["native_id"] == 9001 and observed["source"]["issue_id"] == "7"
    assert observed["issue"]["body"] == body and observed["issue"]["labels"] == ["agent-ready", "design"]
    assert observed["issue"]["updated_at"] == document["updated_at"] and observed["context_only"] is True
    assert observed["response"] == {"sha256": hashlib.sha256(source.raw).hexdigest(), "etag": '"r1"'}
    assert source.calls == [{"path": path, "headers": source.calls[0]["headers"], "method": "GET"}]
    assert source.calls[0]["headers"][auth_header] == auth_value
    assert "fixture-token" not in json.dumps(observed)
    contracts.validate(observed, contracts.ISSUE_OBSERVATION, "Public observation")
    document["title"] = "Edited by a human"
    source.raw = json.dumps(document).encode()
    edited = backend.read("7", authenticated=True)
    assert edited["response"]["sha256"] != observed["response"]["sha256"]
    assert edited["issue"]["updated_at"] == observed["issue"]["updated_at"]


def test_anonymous_read_sends_no_auth_headers_and_doctor_is_offline(source):
    binding = bind(source, "gitlab")
    source.raw = json.dumps(native("gitlab", None)).encode()
    observed = issue_backends.for_binding(binding).read("7")
    assert observed["issue"]["body"] == ""
    assert not {"Authorization", "Private-Token"} & source.calls[0]["headers"].keys()
    assert len(source.calls) == 1 and source.calls[0]["method"] == "GET"
    before = len(source.calls)
    check = next(item for item in tools.doctor(source.state, "demo")["checks"] if item["layer"] == "tracker")
    assert check["authentication"] == "not_required" and check["connectivity"] == "not_checked"
    assert len(source.calls) == before


def test_credentials_and_redirects_cannot_escape_into_errors_or_another_request(source, monkeypatch):
    binding = bind(source, "github", token_env="ERGORA_FIXTURE_ISSUE_TOKEN")  # noqa: S106
    backend = issue_backends.for_binding(binding)
    monkeypatch.delenv("ERGORA_FIXTURE_ISSUE_TOKEN", raising=False)
    with pytest.raises(ValueError, match="environment variable"):
        backend.read("7")
    monkeypatch.setenv("ERGORA_FIXTURE_ISSUE_TOKEN", "not-a-real-secret\r\nInjected: value")
    with pytest.raises(ValueError) as invalid:
        backend.read("7")
    assert "not-a-real-secret" not in str(invalid.value) and source.calls == []
    monkeypatch.setenv("ERGORA_FIXTURE_ISSUE_TOKEN", "fixture-token")
    source.status = 302
    source.headers["Location"] = source.url + "/credential-target"
    with pytest.raises(ValueError, match="HTTP 302"):
        backend.read("7")
    assert [call["path"] for call in source.calls] == ["/repos/team/repo/issues/7"]


@pytest.mark.parametrize("scenario", ["wrong-number", "global-id-as-iid", "pull-request", "labels-as-text", "incident", "oversize", "truncated", "unavailable"])
def test_untrusted_or_incomplete_responses_never_become_observations(source, scenario):
    provider = "gitlab" if scenario in ("global-id-as-iid", "labels-as-text", "incident") else "github"
    binding = bind(source, provider)
    backend = issue_backends.for_binding(binding)
    document = native(provider)
    if scenario == "wrong-number":
        document["number"] = 8
    elif scenario == "global-id-as-iid":
        document["iid"] = document["id"]
    elif scenario == "pull-request":
        document["pull_request"] = {"url": "https://example.invalid/pr"}
    elif scenario == "labels-as-text":
        document["labels"] = "agent-ready"
    elif scenario == "incident":
        document["issue_type"] = "incident"
    source.raw = json.dumps(document).encode() if scenario != "oversize" else b"x" * (1_048_576 + 1)
    if scenario == "truncated":
        source.declared_length = len(source.raw) + 100
    if scenario == "unavailable":
        source.status = 503
        source.raw = b"provider-internal-sensitive-error"
    with pytest.raises(ValueError) as rejected:
        backend.read("7")
    assert "provider-internal-sensitive-error" not in str(rejected.value)
    assert len(source.calls) == 1


def test_bootstrap_exposes_read_only_tracker_catalog_without_legacy_issue_routes(source):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from ergora.interfaces.http.web import create_app

    bind(source, "gitlab")
    with TestClient(create_app(source.state.root), base_url="http://127.0.0.1:8977") as client:
        bootstrap = client.get("/api/bootstrap").json()
        tracker = bootstrap["tools"]["tracker"]
        assert {item["tool"] for item in tracker} == {"manual", "github", "gitlab"}
        for item in tracker:
            assert not any(op.startswith("issue.writeback") for op in item["operations"])
        assert client.get("/api/projects/demo/issues/7").status_code == 404
        assert client.get("/api/projects/demo/issue-snapshots").status_code == 404
        assert client.get("/api/projects/demo/issue-writebacks/" + "0" * 64).status_code == 404


@pytest.mark.parametrize("provider,project", [("github", "team/repo"), ("gitlab", "team/sub/repo")])
@pytest.mark.parametrize(
    "bad_api_url",
    [
        "",
        " https://api.github.com",
        "https://api.github.com ",
        "https://api.github.com/a b",
        "https://api.github.com\r\nX-Hdr: 1",
        "https://api.github.com\t",
        "https://api.github.com\u00a0",
        "https://api.github.com\u2028",
        "https://api.github.com\x00",
        "https://api.github.com\x01",
        "https://api.github.com\x1b",
        "https://api.github.com\x1f",
        "https://api.github.com\x7f",
        "https://api.github.com\x80",
        "https://api.github.com\x85",
        "https://api.github.com\x9f",
    ],
)
def test_tracker_identity_rejects_whitespace_and_control_characters(provider, project, bad_api_url):
    with pytest.raises(ValueError, match="whitespace|control"):
        issue_identity.tracker_identity({"tool": provider, "project": project, "api_url": bad_api_url})


@pytest.mark.parametrize(
    "binding,expected_api_url",
    [
        ({"tool": "github", "project": "team/repo", "api_url": "https://api.github.com/"}, "https://api.github.com"),
        (
            {"tool": "gitlab", "project": "team/sub/repo", "api_url": "http://127.0.0.1:8080/api/v4/"},
            "http://127.0.0.1:8080/api/v4",
        ),
    ],
)
def test_tracker_identity_accepts_clean_https_and_loopback_http_urls(binding, expected_api_url):
    resolved = issue_identity.tracker_identity(binding)
    assert resolved == {"provider": binding["tool"], "api_url": expected_api_url, "project": binding["project"]}


def _snapshot_for(source, binding: dict, provider: str) -> dict:
    source.raw = json.dumps(native(provider)).encode()
    observed = issue_backends.for_binding(binding).read("7")
    observation = {
        **observed,
        "project": {"id": "demo", "revision": 3},
        "configuration_sha256": "a" * 64,
    }
    payload = {"schema_version": 1, "observation": observation, "tracker_binding": binding}
    return {
        "schema_version": 1,
        "sha256": canonical_sha256(payload),
        "first_observed_at": "2026-11-11T01:02:03Z",
        "payload": payload,
    }


@pytest.mark.parametrize("provider", ["github", "gitlab"])
@pytest.mark.parametrize("mode", ["direct", "env", "explicit"])
def test_tracker_transport_is_preserved_outside_identity(source, provider, mode):
    original = bind(source, provider)
    binding = {**original, "proxy_mode": mode, "no_proxy": ["127.0.0.1"]}
    if mode == "explicit":
        binding["proxy_url"] = "http://proxy.example/"
    bindings.validate_binding("tracker", binding)
    assert issue_backends.for_binding(binding).binding == binding
    assert issue_identity.tracker_identity(binding) == issue_identity.tracker_identity(original)
    projects.bind(source.state, "demo", "tracker", binding, 2)
    snapshot = _snapshot_for(source, binding, provider)
    issue_identity.validate_snapshot(snapshot)
    assert snapshot["payload"]["tracker_binding"] == binding


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_tracker_rejects_invalid_transport_in_live_and_frozen_bindings(source, provider):
    original = bind(source, provider)
    snapshot = _snapshot_for(source, original, provider)
    for fields in ({"proxy_mode": "explicit", "proxy_url": "http://user:fixture@proxy.example"},
                   {"proxy_mode": "explicit"}, {"proxy_url": "http://proxy.example"},
                   {"no_proxy": ["invalid,entry"]}):
        binding = {**original, **fields}
        snapshot["payload"]["tracker_binding"] = binding
        snapshot["sha256"] = canonical_sha256(snapshot["payload"])
        for validate, value in ((issue_identity.tracker_identity, binding), (issue_backends.for_binding, binding),
                                (issue_identity.validate_snapshot, snapshot)):
            with pytest.raises(ValueError, match="proxy") as exc:
                validate(value)
            assert "fixture" not in str(exc.value)


def _github_readonly_tool(source, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    source.provider = "github"
    configure_remote(source, "a" * 40, "b" * 40, "feature/demo", "main")
    binding = remote_readonly.build_readonly_binding(
        "team/repo",
        api_url=source.url,
        token_env=remote_readonly.DEFAULT_GITHUB_TOKEN_ENV,
        allow_custom_api_url=True,
    )
    return remote_readonly.GitHubReadOnlyTool(binding)


def test_github_readonly_refs_distinguish_resolved_and_404_without_sensitive_fields(source, monkeypatch):
    tool = _github_readonly_tool(source, monkeypatch)
    resolved = tool.inspect_branch_refs("feature/demo", "main")
    assert resolved["mode"] == "read-only"
    assert resolved["refs"]["repository"]["native_id"] == 88
    assert resolved["refs"]["head"]["ref"] == "refs/heads/feature/demo"
    assert resolved["refs"]["head"]["sha"] == "a" * 40
    assert resolved["refs"]["head"]["resolution"] == "resolved"
    assert resolved["refs"]["base"]["ref"] == "refs/heads/main"
    assert resolved["refs"]["base"]["sha"] == "b" * 40
    assert all(
        resolved["refs"][key]["observed_at"] and len(resolved["refs"][key]["response_sha256"]) == 64
        for key in ("repository", "head", "base")
    )
    assert "sensitive-fixture-clone-token" not in json.dumps(resolved)
    assert len(source.calls) == 3 and all(call["method"] == "GET" for call in source.calls)

    source.remote_status = 404
    missing = tool.inspect_branch_refs("feature/demo", "main")
    for key in ("head", "base"):
        assert missing["refs"][key]["resolution"] == "not_found_or_not_visible"
        assert missing["refs"][key]["http_status"] == 404
        assert missing["refs"][key]["sha"] is None
    assert all(call["method"] == "GET" for call in source.calls)


@pytest.mark.parametrize("failure", ["repository", "ref", "object"])
def test_github_readonly_refs_reject_wrong_repository_inexact_ref_or_non_commit(source, monkeypatch, failure):
    tool = _github_readonly_tool(source, monkeypatch)

    def transform(kind, document):
        if failure == "repository" and kind == "repository":
            document["full_name"] = "another/repository"
        if kind == "ref":
            if failure == "ref":
                document["ref"] += "-same-prefix"
            if failure == "object":
                document["object"]["type"] = "tag"
        return document

    source.remote_transform = transform
    with pytest.raises(ValueError, match="repository identity|exact branch ref"):
        tool.inspect_branch_refs("feature/demo", "main")


@pytest.mark.parametrize("status", [301, 403, 429])
def test_github_readonly_refs_do_not_treat_transport_errors_as_missing_or_retry(source, monkeypatch, status):
    tool = _github_readonly_tool(source, monkeypatch)
    source.remote_status = status
    with pytest.raises(ValueError, match=f"HTTP {status}"):
        tool.inspect_branch_refs("feature/demo", "main")
    assert len(source.calls) == 2 and all(call["method"] == "GET" for call in source.calls)
