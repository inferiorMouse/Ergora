import json
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue

import pytest
from fixtures import workflow_support

import ergora.configuration.bindings as bindings
import ergora.configuration.projects as projects
import ergora.improvement.memory as memory
from ergora.issues.identity import tracker_identity
from ergora.issues.remote_readonly import build_readonly_binding
from ergora.storage.state import State, file_lock


@pytest.fixture
def memories(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    state = State(tmp_path / "data")
    for project in ("alpha", "beta"):
        projects.create(state, project, repo)
    return state


def test_memory_scope_corrections_deletion_and_backup_restore(memories, tmp_path):
    state = memories
    source = {"uri": "git:docs/design.md", "revision": "commit-one"}
    first = memory.save(state, "alpha", "Use port 8000", source)
    assert memory.search(State(state.root), "alpha", "8000")["results"][0]["source"] == source
    child = subprocess.run([sys.executable, "-m", "ergora", "--home", str(state.root), "project", "memory", "search", "alpha", "8000"],
                           check=True, capture_output=True, text=True)
    assert json.loads(child.stdout)["results"][0]["id"] == first["id"]
    assert memory.search(state, "beta", "8000")["results"] == []
    memory.save(state, "alpha", "Use port 9000", {**source, "revision": "commit-two"}, first["id"], 1)
    assert memory.search(state, "alpha", "8000")["results"] == []
    with pytest.raises(ValueError, match="revision changed"):
        memory.save(state, "alpha", "stale edit", source, first["id"], 1)
    memory.restore(state, "alpha", first["id"], 1, 2)
    assert memory.search(state, "alpha", "8000")["results"]
    backup = tmp_path / "backup"
    shutil.copytree(state.root, backup)
    assert memory.search(State(backup), "alpha", "8000")["results"]
    memory.delete(state, "alpha", first["id"], 3)
    assert memory.records(state, "alpha") == []
    assert all(not v["text"] and not v["source"] for v in memory.history(state, "alpha", first["id"]))
    with pytest.raises(ValueError, match="cannot be restored"):
        memory.restore(state, "alpha", first["id"], 1, 4)
    with pytest.raises(ValueError, match="Unknown memory"):
        memory.history(state, "beta", first["id"])


def test_expiry_boundary_corrections_and_restoration_preserve_limits(memories, monkeypatch):
    state = memories
    clock = {"now": "2030-04-01T02:00:00+00:00"}
    monkeypatch.setattr(memory, "now", lambda: clock["now"])
    source = {"uri": "manual:measurement", "revision": "fixed-source"}
    permanent = memory.save(state, "alpha", "permanent observation", source)
    bounded = memory.save(state, "alpha", "bounded observation", source,
                          expires_at="2030-04-01T10:30:00+08:00")
    assert "expires_at" not in permanent
    assert bounded["expires_at"] == "2030-04-01T02:30:00+00:00"
    assert len(memory.search(state, "alpha", "observation")["results"]) == 2
    clock["now"] = bounded["expires_at"]
    assert memory.search(state, "alpha", "observation")["results"] == [permanent]
    catalog = memory.catalog(state, "alpha")
    assert catalog["observed_at"] == clock["now"]
    assert catalog["records"][0] == {"record": bounded, "validity": "expired"}
    assert memory.history(state, "alpha", bounded["id"]) == [bounded]
    corrected = memory.save(state, "alpha", "corrected observation", source, bounded["id"], 1)
    assert corrected["expires_at"] == bounded["expires_at"]
    assert memory.records(state, "alpha") == [permanent]
    with pytest.raises(ValueError, match="timezone"):
        memory.save(state, "alpha", "invalid limit", source, bounded["id"], 2,
                    expires_at="2030-04-01T03:00:00")
    assert len(memory.history(state, "alpha", bounded["id"])) == 2
    unlimited = memory.save(state, "alpha", "explicitly renewed", source, bounded["id"], 2, expires_at=None)
    assert "expires_at" not in unlimited and unlimited in memory.records(state, "alpha")
    restored = memory.restore(state, "alpha", bounded["id"], 1, 3)
    assert restored["expires_at"] == bounded["expires_at"] and restored["text"] == bounded["text"]
    assert memory.records(state, "alpha") == [permanent]
    memory.delete(state, "alpha", bounded["id"], 4)
    assert memory.catalog(state, "alpha")["records"][0]["validity"] == "deleted"
    with pytest.raises(ValueError, match="cannot be restored"):
        memory.restore(state, "alpha", bounded["id"], 1, 5)


def test_reme_revalidates_inflight_results_and_cleans_expired_mirrors(memories, monkeypatch):
    state = memories
    clock = {"now": "2030-04-01T02:00:00+00:00"}
    monkeypatch.setattr(memory, "now", lambda: clock["now"])
    projects.bind(state, "alpha", "memory", {"tool": "reme", "endpoint": "https://reme.invalid"}, 1)
    source = {"uri": "manual:measurement", "revision": "fixed-source"}
    bounded = memory.save(state, "alpha", "expiring observation", source, expires_at="2030-04-01T02:30:00Z")
    deleted = memory.save(state, "alpha", "deleted observation", source)
    corrected = memory.save(state, "alpha", "old observation", source)
    files, calls = {}, []

    def remote(binding, operation, payload):
        calls.append((operation, payload))
        if operation == "write":
            files[payload["path"]] = payload["content"]
        elif operation == "delete":
            files.pop(payload["path"], None)
        else:
            # Local state changes while the remote request is in flight.
            clock["now"] = bounded["expires_at"]
            memory.delete(state, "alpha", deleted["id"], 1)
            memory.save(state, "alpha", "new observation", source, corrected["id"], 1)
            return {"success": True, "metadata": {"results": [
                {"path": path, "text": "untrusted remote text"} for path in [*files, "digest/ergora/beta/foreign.md"]]}}
        return {"success": True, "metadata": {}}

    monkeypatch.setattr(memory, "_job", remote)
    result = memory.search(state, "alpha", "observation")
    assert result["observed_at"] == clock["now"] and result["results"] == []
    assert len(files) == 3
    assert memory.sync(state, "alpha")["changes_acknowledged"] == 3
    assert files == {f"digest/ergora/alpha/{corrected['id']}.md": "new observation"}
    assert len([operation for operation, _ in calls if operation == "delete"]) == 2
    assert memory.sync(state, "alpha")["changes_acknowledged"] == 0


@pytest.fixture
def reme_memory(memories):
    projects.bind(memories, "alpha", "memory", {"tool": "reme", "endpoint": "https://a.invalid"}, 1)
    doc = memory.save(memories, "alpha", "original text", {"uri": "manual:note", "revision": "r1"})
    return memories, doc


def _mirror_revision(state, doc):
    with state.connect() as db:
        row = db.execute("SELECT revision FROM memory_mirrors WHERE project=? AND endpoint=? AND id=?",
                         ("alpha", "https://a.invalid", doc["id"])).fetchone()
    return row[0] if row else None


@contextmanager
def _park_first_mirror_request(state, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    requests = []
    completed = Queue()

    def remote(binding, operation, payload):
        request = (binding["endpoint"], operation, payload)
        requests.append(request)
        if len(requests) == 1:
            entered.set()
            assert release.wait(10), "The parked request was never released"
        completed.put(request)
        return {"success": True}

    monkeypatch.setattr(memory, "_job", remote)
    with ThreadPoolExecutor(max_workers=2) as workers:
        original = workers.submit(memory.sync, state, "alpha")
        try:
            assert entered.wait(5), "The first request never reached ReMe"
            yield workers, original, requests[0], completed
        finally:
            release.set()


def test_reme_peer_can_save_read_and_sync_another_item_while_a_write_is_parked(reme_memory, monkeypatch):
    state, first = reme_memory
    second = memory.save(state, "alpha", "second text", first["source"])
    with _park_first_mirror_request(state, monkeypatch) as (workers, original, parked, completed):
        peer_doc = second if first["id"] == parked[2]["name"] else first
        edit = memory.save(state, "alpha", "updated text", peer_doc["source"], peer_doc["id"], 1)
        assert memory.history(state, "alpha", peer_doc["id"]) == [peer_doc, edit]
        peer = workers.submit(memory.sync, state, "alpha")
        _, operation, payload = completed.get(timeout=5)
        assert (operation, payload["name"], payload["content"]) == ("write", edit["id"], edit["text"])

    assert original.result()["changes_acknowledged"] == peer.result()["changes_acknowledged"] == 1
    assert completed.get_nowait() == parked
    assert completed.empty()  # The original plan also included the superseded peer text.
    assert _mirror_revision(state, edit) == 2


def test_reme_peer_can_sync_the_same_item_to_another_endpoint_while_a_write_is_parked(reme_memory, monkeypatch):
    state, _ = reme_memory
    with _park_first_mirror_request(state, monkeypatch) as (workers, original, parked, completed):
        projects.bind(state, "alpha", "memory", {"tool": "reme", "endpoint": "https://b.invalid"}, 2)
        peer = workers.submit(memory.sync, state, "alpha")
        assert completed.get(timeout=5) == ("https://b.invalid", "write", parked[2])

    assert original.result()["changes_acknowledged"] == peer.result()["changes_acknowledged"] == 1
    assert completed.get_nowait() == parked and completed.empty()


def test_reme_sync_can_resume_either_of_two_occupied_targets(reme_memory, monkeypatch):
    state, first = reme_memory
    second = memory.save(state, "alpha", "second text", first["source"])
    releases = {doc["id"]: threading.Event() for doc in (first, second)}
    entered = Queue()
    updated = threading.Event()

    def remote(binding, operation, payload):
        if payload["metadata"]["ergora_revision"] == 1:
            entered.put(payload["name"])
            assert releases[payload["name"]].wait(15)
        else:
            updated.set()
        return {"success": True}

    monkeypatch.setattr(memory, "_job", remote)
    with ThreadPoolExecutor(max_workers=3) as workers:
        try:
            original = workers.submit(memory.sync, state, "alpha")
            parked = entered.get(timeout=5)
            peer = workers.submit(memory.sync, state, "alpha")
            available = entered.get(timeout=5)
            assert available != parked
            memory.save(state, "alpha", "new revision", first["source"], available, 1)
            retrying = threading.Event()
            attempted = set()

            def observe_lock(path, **options):
                if path in attempted:
                    retrying.set()
                attempted.add(path)
                return file_lock(path, **options)

            monkeypatch.setattr(memory, "file_lock", observe_lock)
            newest = workers.submit(memory.sync, state, "alpha")
            assert retrying.wait(5), "The newest sync never encountered both busy targets"
            releases[available].set()
            assert updated.wait(5), "The available target is waiting for an unrelated request"
        finally:
            for release in releases.values():
                release.set()
        assert sum(task.result()["changes_acknowledged"] for task in (original, peer, newest)) == 2


@pytest.mark.parametrize("first_operation", ["write", "delete"])
def test_reme_orders_a_write_and_delete_and_rejects_the_stale_ack(reme_memory, monkeypatch, first_operation):
    state, doc = reme_memory
    if first_operation == "delete":
        monkeypatch.setattr(memory, "_job", lambda *_: {"success": True})
        memory.sync(state, "alpha")
        memory.delete(state, "alpha", doc["id"], 1)
    with _park_first_mirror_request(state, monkeypatch) as (workers, original, parked, completed):
        assert parked[1] == first_operation
        if first_operation == "write":
            memory.delete(state, "alpha", doc["id"], 1)
        else:
            memory.save(state, "alpha", "renewed", doc["source"], doc["id"], 2)
        contended = threading.Event()

        def observe_lock(path, **options):
            if path.name != "memory-alpha.lock" and not contended.is_set():
                with pytest.raises(BlockingIOError), file_lock(path, blocking=False):
                    pass
                contended.set()
            return file_lock(path, **options)

        monkeypatch.setattr(memory, "file_lock", observe_lock)
        revisions_at_send = []
        send = memory._job

        def observe_send(binding, operation, payload):
            revisions_at_send.append(_mirror_revision(state, doc))
            return send(binding, operation, payload)

        monkeypatch.setattr(memory, "_job", observe_send)
        peer = workers.submit(memory.sync, state, "alpha")
        assert contended.wait(5), "The peer never reached the in-flight target"
        assert completed.empty()

    assert original.result()["changes_acknowledged"] == 0
    assert peer.result()["changes_acknowledged"] == 1
    assert completed.get_nowait() == parked
    _, operation, payload = completed.get_nowait()
    assert payload["path"] == parked[2]["path"] and completed.empty()
    if first_operation == "write":
        assert operation == "delete" and revisions_at_send == [0]
        assert _mirror_revision(state, doc) is None
    else:
        assert operation == "write" and payload["content"] == "renewed" and revisions_at_send == [1]
        assert _mirror_revision(state, doc) == 3


@pytest.mark.parametrize("change", ["binding", "expiry"])
def test_reme_ack_rechecks_binding_and_expiry_at_the_same_revision(reme_memory, monkeypatch, change):
    state, doc = reme_memory
    clock = {"now": "2030-04-01T02:00:00+00:00"}
    monkeypatch.setattr(memory, "now", lambda: clock["now"])
    doc = memory.save(state, "alpha", doc["text"], doc["source"], doc["id"], 1, expires_at="2030-04-01T02:30:00Z")
    calls = []

    def remote(binding, operation, payload):
        calls.append((operation, binding.get("token_env")))
        if len(calls) == 1:
            if change == "binding":
                projects.bind(state, "alpha", "memory", {**binding, "token_env": "ROTATED_REME_FIXTURE"}, 2)
            else:
                clock["now"] = doc["expires_at"]
        return {"success": True}

    monkeypatch.setattr(memory, "_job", remote)
    assert memory.sync(state, "alpha")["changes_acknowledged"] == 0
    assert _mirror_revision(state, doc) == 0
    assert memory.sync(state, "alpha")["changes_acknowledged"] == 1
    assert calls == [("write", None), ("write", "ROTATED_REME_FIXTURE") if change == "binding" else ("delete", None)]


@pytest.mark.parametrize("active", [{"tool": "sqlite"}, {"tool": "reme", "endpoint": "https://a.invalid",
                                                          "token_env": "CURRENT_REME_FIXTURE"}])
def test_reme_recall_uses_the_selected_credential_snapshot(reme_memory, monkeypatch, active):
    state, doc = reme_memory
    calls = []

    def remote(binding, operation, payload):
        calls.append((operation, binding.get("token_env")))
        if operation == "search":
            return {"success": True, "metadata": {"results": [{"path": path} for path in payload["search_filter"]["paths"]]}}
        return {"success": True}

    monkeypatch.setattr(memory, "_job", remote)
    memory.sync(state, "alpha")
    selected = projects.bind(state, "alpha", "memory", {"tool": "reme", "endpoint": "https://a.invalid",
                             "token_env": "ROTATED_REME_FIXTURE"}, 2)
    projects.bind(state, "alpha", "memory", active, 3)
    edit = memory.save(state, "alpha", "updated text", doc["source"], doc["id"], 1)
    assert memory.search(state, "alpha", "updated", project=selected)["results"] == [edit]
    memory.delete(state, "alpha", doc["id"], 2)
    assert memory.sync(state, "alpha")["changes_acknowledged"] == 1
    assert calls == [("write", None), ("write", "ROTATED_REME_FIXTURE"), ("search", "ROTATED_REME_FIXTURE"),
                     ("delete", active.get("token_env", "ROTATED_REME_FIXTURE"))]


def test_reme_retries_when_the_clock_reverses_during_an_expiry_delete(reme_memory, monkeypatch):
    state, doc = reme_memory
    before = "2030-04-01T02:00:00+00:00"
    expiry = "2030-04-01T02:30:00+00:00"
    clock = {"now": before}
    monkeypatch.setattr(memory, "now", lambda: clock["now"])
    doc = memory.save(state, "alpha", doc["text"], doc["source"], doc["id"], 1, expires_at=expiry)
    files = {}

    def remote(binding, operation, payload):
        if operation == "delete":
            del files[payload["path"]]
            clock["now"] = before
        else:
            files[payload["path"]] = payload["content"]
        return {"success": True}

    monkeypatch.setattr(memory, "_job", remote)
    assert memory.sync(state, "alpha")["changes_acknowledged"] == 1
    clock["now"] = expiry
    assert memory.sync(state, "alpha")["changes_acknowledged"] == 0 and not files
    assert memory.sync(state, "alpha")["changes_acknowledged"] == 1
    assert list(files.values()) == [doc["text"]]


def test_reme_timeout_leaves_failed_rebuild_dirty_and_releases_locks(reme_memory, monkeypatch):
    state, doc = reme_memory
    monkeypatch.setattr(memory, "_job", lambda *_: {"success": True})
    assert memory.sync(state, "alpha")["changes_acknowledged"] == 1

    def timeout(*_):
        raise TimeoutError("ReMe response timed out")

    monkeypatch.setattr(memory, "_job", timeout)
    with pytest.raises(TimeoutError, match="timed out"):
        memory.sync(state, "alpha", rebuild=True)
    assert _mirror_revision(state, doc) == 0
    for path in (state.root / "locks").rglob("*.lock"):
        with file_lock(path, blocking=False):
            assert path.stat().st_size == 0
    monkeypatch.setattr(memory, "_job", lambda *_: {"success": True})
    assert memory.sync(state, "alpha")["changes_acknowledged"] == 1
    assert _mirror_revision(state, doc) == doc["revision"]


def test_reme_rejects_cleartext_project_and_saved_mirror(memories, monkeypatch):
    binding = {"tool": "reme", "endpoint": "http://reme.invalid", "token_env": "SAVED_REME_FIXTURE"}
    monkeypatch.setenv("SAVED_REME_FIXTURE", "saved-fixture-token")
    with pytest.raises(ValueError, match="HTTP only on loopback"):
        projects.bind(memories, "alpha", "memory", binding, 1)

    def reject_connection(_connection):
        pytest.fail("A non-loopback HTTP endpoint reached the socket")

    monkeypatch.setattr(HTTPConnection, "connect", reject_connection)
    doc = memory.save(memories, "alpha", "canonical source", {"uri": "manual:note", "revision": "r1"})
    previous_project = memories.project("alpha")
    previous_project["bindings"]["memory"] = binding
    with pytest.raises(ValueError, match="HTTP only on loopback"):
        memory.sync(memories, "alpha", project=previous_project)
    with memories.connect() as db:
        assert db.execute("SELECT 1 FROM memory_mirrors").fetchone() is None
        db.execute("INSERT INTO memory_mirrors VALUES (?, ?, ?, ?, ?)",
                   ("alpha", binding["endpoint"], doc["id"], 1, json.dumps(binding)))
    memory.delete(memories, "alpha", doc["id"], 1)

    with pytest.raises(ValueError, match="HTTP only on loopback"):
        memory.sync(memories, "alpha")
    with memories.connect() as db:
        row = db.execute("SELECT revision FROM memory_mirrors WHERE project=? AND endpoint=? AND id=?",
                         ("alpha", binding["endpoint"], doc["id"])).fetchone()
    assert row["revision"] == 1


def _binding_with_url(layer: str, url: str) -> dict[str, str]:
    if layer == "memory":
        return {"tool": "reme", "endpoint": url}
    if layer == "reviewer":
        return {
            "tool": "deepseek-harness",
            "python": sys.executable,
            "model": "deepseek-chat",
            "base_url": url,
            "api_key_env": "DEEPSEEK_API_KEY",
        }
    if layer == "tracker":
        return {"tool": "github", "project": "octo/repo", "api_url": url}
    raise AssertionError(f"Unexpected layer: {layer}")


_LAYER_URL_ERRORS = {
    "memory": "ReMe endpoint requires HTTPS",
    "reviewer": "DeepSeek base_url requires HTTP",
    "tracker": "Tracker API requires HTTPS",
}


@pytest.mark.parametrize("api_url", [
    "https://example.invalid/api?",
    "https://example.invalid/api#",
    "https://example.invalid:0/api",
    "https://example.invalid|other/api",
    "https://fixture-user:fixture-secret@example.invalid:bad/api",
])
def test_tracker_and_readonly_tool_reject_invalid_urls_without_exposing_credentials(api_url):
    with pytest.raises(ValueError) as identity_error:
        tracker_identity(_binding_with_url("tracker", api_url))
    with pytest.raises(ValueError) as readonly_error:
        build_readonly_binding("octo/repo", api_url=api_url, allow_custom_api_url=True)
    for error in (identity_error, readonly_error):
        assert api_url not in str(error.value)
        assert "fixture-user" not in str(error.value) and "fixture-secret" not in str(error.value)


@pytest.mark.parametrize("layer", ["tracker", "memory", "reviewer"])
def test_binding_rejects_credentials_before_schema_diagnostics(layer):
    api_url = "https://fixture-user:fixture-secret@ host.invalid/\x00"
    with pytest.raises(ValueError) as refusal:
        bindings.validate_binding(layer, _binding_with_url(layer, api_url))
    assert "fixture-user" not in str(refusal.value) and "fixture-secret" not in str(refusal.value)
    assert refusal.value.__cause__ is None


def test_tracker_identity_retains_historical_api_spelling():
    binding = {"tool": "gitlab", "project": "Team/Sub/Repo", "api_url": "HTTPS://Git.Example.Test.:0443/api/v4///"}
    assert tracker_identity(binding) == {
        "provider": "gitlab", "project": "Team/Sub/Repo", "api_url": "HTTPS://Git.Example.Test.:0443/api/v4",
    }


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://reme.example.com/api\r\nX-Hdr: 1",
        "https://reme.example.com/a b",
        "https://reme.example.com/api\t1",
        "https://reme.example.com/api\x00",
        "https://reme.example.com/api\x1f",
        "https://reme.example.com/api\x7f",
        "https://reme.example.com/api\x80",
        "https://reme.example.com/api\x85",
        "https://reme.example.com/api\x9f",
        " https://reme.example.com/api",
        "https://reme.example.com/api ",
        "https://reme.example.com/api\u00a0",
        "https://reme.example.com/api\u2028",
        "https://reme.example.com/api\u2029",
        "",
    ],
)
def test_validate_reme_binding_rejects_url_whitespace_and_control_characters(bad_url):
    with pytest.raises(ValueError, match="ReMe endpoint requires HTTPS"):
        bindings.validate_binding("memory", _binding_with_url("memory", bad_url))


@pytest.mark.parametrize(("layer", "suffix", "error"), [
    ("reviewer", "\r\nnext", "DeepSeek base_url requires HTTP"),
    ("tracker", "\x7f", "Tracker API requires HTTPS"),
])
def test_other_http_bindings_use_the_url_guard(layer, suffix, error):
    with pytest.raises(ValueError, match=error):
        bindings.validate_binding(layer, _binding_with_url(layer, "https://example.invalid/api" + suffix))


@pytest.mark.parametrize("layer", ["memory", "reviewer", "tracker"])
@pytest.mark.parametrize(
    "bad_url",
    [
        "https://reme.example.com/api?",
        "https://reme.example.com/api#",
        "https://reme.example.com/api?#",
        "https://reme.example.com/api?/",
        "https://reme.example.com/api#/",
        "https://reme.example.com?",
        "https://reme.example.com#",
        "https://reme.example.com/api?k=v",
        "https://reme.example.com/api#frag",
        "https://reme.example.com/api\x80",
        "https://reme.example.com/api\x9f",
        "https://api.example.test|backup/v1",
        "https://api.example.com\\evil/v1",
        "https://api_host.example.com/v1",
        "https://api<bad>.example.com/v1",
        "https://api{bad}.example.com/v1",
        "https://api^bad.example.com/v1",
        "https://api`bad.example.com/v1",
        "https://api\"bad.example.com/v1",
        "https://a..b.example.com/api",
        "https://.example.com/api",
        "https://example.com./api",
        "https://-example.com/api",
        "https://example-.com/api",
        f"https://{'a' * 64}.example.com/api",
        f"https://{'.'.join(['a' * 63] * 4)}/api",
        "https://999.999.999.999/api",
        "https://127.1/api",
        "https://0177.0.0.1/api",
        "https://2130706433/api",
        "https://api.example.\u212aom/api",
        "https://bücher.example.com/api",
        "https://::1/api",
        "https://[gggg::1]/api",
        "https://[::1|bad]/api",
        "https://[::1%eth0]/api",
        "https://[fe80::1%25eth0]/api",
        "https://[127.0.0.1]/api",
        "https://[::1]extra/api",
        "https://[::1/api",
        "https://@reme.example.com/api",
        "https://:@reme.example.com/api",
        "https://reme.example.com:0/api",
        "https://[::1]:0/api",
        "https://reme.example.com:/api",
        "https://[::1]:/api",
        "https://reme.example.com:65536/api",
        "https://reme.example.com:abc/api",
    ],
)
def test_validate_binding_rejects_empty_delimiters_malformed_hosts_c1_and_bad_ports(layer, bad_url):
    with pytest.raises(ValueError, match=_LAYER_URL_ERRORS[layer]):
        bindings.validate_binding(layer, _binding_with_url(layer, bad_url))


@pytest.mark.parametrize("layer", ["memory", "reviewer", "tracker"])
@pytest.mark.parametrize(
    "valid_url",
    [
        "https://reme.example.com/api",
        "https://reme.example.com/api/v1%20test%3Fok",
        "https://reme.example.com:8443/api/v1%20test%3Fok%23frag",
        "https://127.0.0.1:8443/api",
        "https://[2001:db8::1]/api",
        "https://[2001:db8::1]:8443/api/v1%20test%3Fok",
        "https://xn--bcher-kva.example.com/api",
        "https://3com.example-1.com/api",
        "http://127.0.0.1:8080/api",
        "http://[::1]:8080/api",
        "http://localhost:8080/api",
        "http://localhost/api",
    ],
)
def test_validate_binding_accepts_valid_https_and_loopback_http_urls(layer, valid_url):
    bindings.validate_binding(layer, _binding_with_url(layer, valid_url))


def test_reme_protocol_sync_filters_scope_and_propagates_deletion(memories, monkeypatch):
    calls, files = [], {}
    fail = {"search": False, "redirect": True}
    auth = {"expected": "Bearer old-fixture-token"}
    monkeypatch.setenv("OLD_REME_FIXTURE", "old-fixture-token")
    monkeypatch.setenv("NEW_REME_FIXTURE", "new-fixture-token")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            calls.append((self.path, None))
            self.send_error(405)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, body))
            result = {"success": True, "answer": "", "metadata": {}}
            if self.headers.get("Authorization") != auth["expected"]:
                result["success"] = False
            elif self.path == "/write" and fail["redirect"]:
                assert isinstance(self.server, ThreadingHTTPServer)
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{self.server.server_port}/write")
                self.end_headers()
                return
            elif self.path == "/write":
                files[body["path"]] = body["content"]
            elif self.path == "/delete":
                files.pop(body["path"], None)
            elif self.path == "/search":
                result["success"] = not fail["search"]
                paths = ["digest/ergora/beta/foreign.md", *files]
                allowed = body["search_filter"]["paths"]
                result["metadata"]["results"] = [{"path": p, "text": "untrusted remote text"}
                                                    for p in paths if p in allowed][:body["limit"]]
                result["metadata"]["results"].append({"path": "digest/ergora/beta/foreign.md", "text": "foreign"})
            data = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        state = memories
        endpoint = f"http://127.0.0.1:{server.server_port}"
        # A proxied request would use an absolute request target at this fixture.
        monkeypatch.setenv("http_proxy", endpoint)
        monkeypatch.setenv("no_proxy", "")
        projects.bind(state, "alpha", "memory", {"tool": "reme", "endpoint": endpoint, "token_env": "OLD_REME_FIXTURE"}, 1)
        doc = memory.save(state, "alpha", "canonical source", {"uri": "manual:note", "revision": "r1"})
        with pytest.raises(ValueError, match=r"ReMe write refused HTTP redirect \(302\)"):
            memory.sync(state, "alpha")
        assert [path for path, _ in calls] == ["/write"] and not files
        fail["redirect"] = False
        assert memory.sync(state, "alpha")["changes_acknowledged"] == 1
        result = memory.search(state, "alpha", "source", limit=1)
        assert result["backend"] == "reme" and result["results"] == [doc]
        files.clear()
        assert memory.sync(state, "alpha")["changes_acknowledged"] == 0
        assert memory.sync(state, "alpha", rebuild=True)["changes_acknowledged"] == 1
        assert memory.search(state, "alpha", "source", limit=1)["results"] == [doc]
        fail["search"] = True
        with pytest.raises(ValueError, match="ReMe search failed"):
            memory.search(state, "alpha", "source")
        fail["search"] = False
        projects.bind(state, "alpha", "memory", {"tool": "reme", "endpoint": endpoint, "token_env": "NEW_REME_FIXTURE"}, 2)
        memory.sync(state, "alpha")
        auth["expected"] = "Bearer new-fixture-token"
        monkeypatch.delenv("OLD_REME_FIXTURE")
        projects.bind(state, "alpha", "memory", {"tool": "sqlite"}, 3)
        memory.delete(state, "alpha", doc["id"], 1)
        assert memory.search(state, "alpha", "source")["results"] == []
        memory.sync(state, "alpha")
        assert files == {} and any(path == "/delete" for path, _ in calls)
        assert memory.sync(state, "alpha")["changes_acknowledged"] == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def memory_retrospective(memories, tmp_path):
    from fixtures.workflow_support import make_evidence, readonly_proposal_manifest, text_evidence

    import ergora.evidence.handoff as handoff

    index, blobs = text_evidence(make_evidence(), ['A failed source observation; cost was not recorded.\r\n'])
    index['project'] = 'alpha'
    packet = tmp_path / 'source.zip'
    collected = handoff.create(index, lambda artifact: blobs[artifact['sha256']], packet)
    manifest = readonly_proposal_manifest(memories, tmp_path / 'manifest')
    record = memory.save(memories, 'alpha', '保留原始限定和完整项目知识。\r\n' * 500,
                         {'uri': 'manual:project', 'revision': 'r1'}, expires_at='2099-01-01T00:00:00Z')
    return memories, packet, record, {
        'packet_sha256': collected['sha256'], 'memory_id': record['id'], 'revision': record['revision'],
        'objective': 'Preserve original uncertainty in useful future project knowledge.',
        'manifest': manifest, 'instance': 'root/propose', 'destination': tmp_path / 'input',
        'max_prompt_bytes': 300000}


def memory_proposal(input_path, result_path, text):
    task = json.loads((input_path / 'task.txt').read_bytes())
    artifact = task['evidence']['artifacts'][0]
    proposal = {'schema_version': 1, 'evidence_sha256': task['evidence']['sha256'],
        'baseline_digest': task['baseline']['digest'],
        'observations': [{'claim': 'The source records one failed observation.', 'uncertainty': 'General applicability is unmeasured.',
            'citations': [{'job_id': artifact['job_id'], 'name': artifact['artifact']['name'], 'sha256': artifact['artifact']['sha256']}]}],
        'negative_results': ['Original failure retained.'], 'cost_and_uncertainty': 'Original cost unknown; no measured gain.',
        'candidate': None if text is None else {'text': text, 'hypothesis': 'Qualified knowledge may generalize better.',
            'applicability': 'This project and the stated source limitations.', 'evaluation_plan': 'Check a distinct holdout observation.'}}
    result_path.write_bytes(json.dumps({'summary': 'Source-bound proposal.', 'artifacts': {'response': json.dumps(proposal)}}).encode())
    return proposal


@pytest.mark.parametrize('creating', [False, True])
def test_memory_retrospective_exports_full_offline_text_for_original_save_and_restore(memory_retrospective, tmp_path, capsys, creating):
    import hashlib

    import ergora.definitions.workflows as workflows
    import ergora.improvement.retrospectives as retrospectives
    import ergora.interfaces.cli as cli

    state, packet, record, options = memory_retrospective
    if creating:
        options.update(memory_id=None, revision=0)
    before = memory.catalog(state, 'alpha')
    prepared = retrospectives.prepare_memory(state, 'alpha', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    frozen = workflows.inspect_input(options['destination'], material=True)
    task = json.loads((options['destination'] / 'task.txt').read_bytes())
    assert task['baseline']['record'] == (None if creating else record)
    assert task['evidence']['artifacts'][0]['text'].endswith('\r\n')
    for leaf in (item for item in frozen['composition']['instances'] if item['kind'] == 'agent'):
        assert all(resource['text'] in leaf['prompt'] for resource in leaf['resources'])
        assert not leaf['permissions']['write'] and not leaf['permissions']['shell'] and not leaf['permissions']['network']
    text = '\ufeff' + record['text'] + '这只是原观察；适用性和成本仍待验证。\r\n'
    result = tmp_path / 'result.json'
    memory_proposal(options['destination'], result, text)
    sha = hashlib.sha256(result.read_bytes()).hexdigest()
    packet.unlink()
    shutil.rmtree(options['manifest'])
    readback = retrospectives.inspect_input(options['destination'], project_id='alpha')
    assert readback['digest'] == prepared['digest'] and readback['retrospective_request'] == task
    unused = tmp_path / 'unused-state'
    assert cli.main(['--home', str(unused), 'workflow', 'plumbing', 'retrospective', 'check-memory', str(options['destination']), str(result),
                     '--result-sha256', sha]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked['input_digest'] == prepared['digest'] and not unused.exists()
    assert retrospectives.check_memory(options['destination'], result, project_id='alpha', input_digest=prepared['digest']) == checked
    assert checked['save']['source'] == {'uri': 'ergora-handoff:sha256:' + options['packet_sha256'],
                                       'revision': task['evidence']['sha256']}
    target = tmp_path / 'candidate'
    receipt = retrospectives.export_memory(options['destination'], result, target, result_sha256=sha,
                                           candidate_digest=checked['candidate_digest'], project_id='alpha', input_digest=prepared['digest'])
    assert (target / 'memory.txt').read_bytes() == text.encode('utf-8')
    assert json.loads((target / 'receipt.json').read_bytes()) == receipt
    assert memory.catalog(state, 'alpha')['records'] == before['records']
    save_args = ['--home', str(state.root), 'project', 'memory', 'save', 'alpha', '--text', str(target / 'memory.txt'),
                 '--source', checked['save']['source']['uri'], '--source-revision', checked['save']['source']['revision']]
    if not creating:
        save_args.extend(['--id', record['id'], '--revision', str(record['revision'])])
    assert cli.main(save_args) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved['text'] == text and saved['source'] == checked['save']['source']
    if creating:
        assert saved['revision'] == 1 and 'expires_at' not in saved and saved['id'] != record['id']
    else:
        assert saved['expires_at'] == record['expires_at']
        with pytest.raises(ValueError, match='revision changed'):
            memory.save(state, 'alpha', **checked['save'])
        restored = memory.restore(state, 'alpha', record['id'], record['revision'], saved['revision'])
        assert restored['text'] == record['text'] and restored['expires_at'] == record['expires_at']
    assert retrospectives.check_memory(options['destination'], result) == checked


@pytest.mark.parametrize('change', ['revision', 'deleted', 'expired'])
def test_memory_retrospective_observes_current_validity_after_source_io(memory_retrospective, monkeypatch, change):
    import ergora.evidence.handoff as handoff
    import ergora.improvement.retrospectives as retrospectives

    state, packet, record, options = memory_retrospective
    original = handoff.evidence

    def reading(*args, **kwargs):
        selected = original(*args, **kwargs)
        if change == 'revision':
            memory.save(state, 'alpha', 'A newer observation.', record['source'], record['id'], record['revision'])
        elif change == 'deleted':
            memory.delete(state, 'alpha', record['id'], record['revision'])
        else:
            monkeypatch.setattr(memory, 'now', lambda: record['expires_at'])
        return selected

    monkeypatch.setattr(handoff, 'evidence', reading)
    with pytest.raises(ValueError, match='changed, expired or was deleted'):
        retrospectives.prepare_memory(state, 'alpha', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    assert not options['destination'].exists()


@pytest.mark.parametrize('change,reason', [
    ('baseline', 'frozen source or baseline'), ('citation', 'citation is absent'),
    ('expiry', 'Retrospective proposal at /candidate'), ('source', 'Retrospective proposal at /candidate'),
    ('oversize', 'Retrospective proposal at /candidate'),
])
def test_memory_retrospective_rejects_misbound_or_authority_changing_results(memory_retrospective, tmp_path, capsys, change, reason):
    import ergora.improvement.retrospectives as retrospectives
    import ergora.interfaces.cli as cli

    state, packet, record, options = memory_retrospective
    retrospectives.prepare_memory(state, 'alpha', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    result = tmp_path / 'result.json'
    proposal = memory_proposal(options['destination'], result, 'A qualified proposed observation.')
    if change == 'baseline':
        proposal['baseline_digest'] = '0' * 64
    elif change == 'citation':
        proposal['observations'][0]['citations'][0]['sha256'] = '0' * 64
    elif change == 'expiry':
        proposal['candidate']['expires_at'] = None
    elif change == 'source':
        proposal['candidate']['source'] = record['source']
    else:
        proposal['candidate']['text'] = 'a' * 100001
    outer = json.loads(result.read_bytes())
    outer['artifacts']['response'] = json.dumps(proposal)
    result.write_bytes(json.dumps(outer).encode())
    unused = tmp_path / 'unused-state'
    assert cli.main(['--home', str(unused), 'workflow', 'plumbing', 'retrospective', 'check-memory', str(options['destination']), str(result)]) == 2
    captured = capsys.readouterr()
    assert not captured.out and reason in captured.err and not unused.exists()
    assert memory.history(state, 'alpha', record['id']) == [record]


def test_memory_retrospective_null_and_explicit_export_selection_cannot_overwrite_input_or_target(memory_retrospective, tmp_path):
    import hashlib

    import ergora.definitions.workflows as workflows
    import ergora.improvement.retrospectives as retrospectives

    state, packet, record, options = memory_retrospective
    prepared = retrospectives.prepare_memory(state, 'alpha', packet, [{'job_id': 'job-1', 'name': 'record'}], **options)
    result = tmp_path / 'result.json'
    target = tmp_path / 'candidate'
    memory_proposal(options['destination'], result, None)
    sha = hashlib.sha256(result.read_bytes()).hexdigest()
    assert retrospectives.check_memory(options['destination'], result)['candidate_digest'] is None
    with pytest.raises(ValueError, match='no memory candidate'):
        retrospectives.export_memory(options['destination'], result, target, result_sha256=sha, candidate_digest='0' * 64)
    memory_proposal(options['destination'], result, 'The source supports only a qualified observation.')
    sha = hashlib.sha256(result.read_bytes()).hexdigest()
    checked = retrospectives.check_memory(options['destination'], result)
    for result_sha, digest, destination, reason in [
        ('0' * 64, checked['candidate_digest'], target, 'original bytes'),
        (sha, '0' * 64, target, 'explicitly selected'),
        (sha, checked['candidate_digest'], options['destination'] / 'candidate', 'frozen input'),
    ]:
        with pytest.raises(ValueError, match=reason):
            retrospectives.export_memory(options['destination'], result, destination,
                                         result_sha256=result_sha, candidate_digest=digest)
    target.mkdir()
    (target / 'preserve.txt').write_bytes(b'keep original\r\n')
    with pytest.raises(ValueError, match='new retrospective export'):
        retrospectives.export_memory(options['destination'], result, target,
                                     result_sha256=sha, candidate_digest=checked['candidate_digest'])
    assert {p.name: p.read_bytes() for p in target.iterdir()} == {'preserve.txt': b'keep original\r\n'}
    assert workflows.inspect_input(options['destination'])['digest'] == prepared['digest']
    assert memory.history(state, 'alpha', record['id']) == [record]
    assert not list(tmp_path.glob('.retrospective-memory-*'))


def _lesson_scope():
    return {"project": "alpha", "repo_identity": "checkout", "commit": "1" * 40,
            "applicability": {"workflow": "review@1.0.0", "platform": "linux"}}


def _lesson_observation(state, *, ambiguous=False, **changes):
    from datetime import UTC, datetime

    from ergora.storage.assets import canonical_sha256

    with state.transaction() as db:
        db.execute("INSERT OR IGNORE INTO autopilot_runs(run_id,project,status,document,updated_at) "
                   "VALUES ('original','alpha','failed','{}','now')")
    source = {"uri": "runs/attempt/stage-timing.json", "revision": "c" * 64}
    signal = {"category": "failure_signature", "signature": "invalid_structured_result", "attempt": "attempt",
              "conditions": "review on linux", "error_sha256": "e" * 64, "source": source, "ambiguous": ambiguous}
    body = {"verified": True, "terminal_status": "failed", "project": "alpha", "run_id": "original",
            "fencing_epoch": 1, "snapshot": "d" * 64, "repo_scope": _lesson_scope(), "evidence_sha256": source["revision"],
            "signals": [signal], "terminal_at": datetime.now(UTC).isoformat(), "wall_seconds": 600, "metered_tokens": 10000, **changes}
    return {**body, "projection_sha256": canonical_sha256(body)}


@pytest.mark.parametrize(("changes", "reason"), [
    ({"signals": [], "terminal_status": "completed"}, "no-eligible-signal"),
    ({"terminal_status": "completed"}, "no-eligible-signal"), ({"terminal_status": "running"}, "unsettled"),
    ({"verified": False}, "insufficient-evidence"), ({"already_distilled": True}, "duplicate"),
    ({"terminal_status": "stopped"}, "unsettled"), ({"metered_tokens": None}, "missing-metering"),
    ({"expires_at": "2000-01-01T00:00:00Z"}, "expired"), ({"evidence_sha256": "f" * 64}, "no-eligible-signal"),
    ({"signals": [], "reason": "arbitrary output"}, "insufficient-evidence"),
    ({"verified": False, "reason": ["not a code"]}, "insufficient-evidence"),
])
def test_no_lesson_needs_no_reservation_or_model(memories, changes, reason):
    from ergora.improvement import lessons

    evidence = _lesson_observation(memories, ambiguous=True, **changes)
    result = lessons.distill_lessons(memories, evidence, recheck=lambda: evidence,
                                     send=lambda _: pytest.fail("unexpected synthesis"))
    assert result == {"status": "no-new-lesson", "reason": reason}
    assert not memory.list_active_local(memories, "alpha")
    assert not (memories.root / "retrospectives").exists()


def test_duplicate_terminal_notifications_preserve_all_local_revisions(memories):
    from datetime import datetime, timedelta

    from ergora.improvement import lessons

    evidence = _lesson_observation(memories)
    def notify(_):
        return lessons.distill_lessons(memories, evidence, recheck=lambda: evidence, send=lambda _: pytest.fail("unexpected synthesis"))
    with ThreadPoolExecutor(4) as pool:
        deliveries = list(pool.map(notify, range(8)))
    assert [row["status"] for row in deliveries].count("recorded") == 1
    assert deliveries.count({"status": "no-new-lesson", "reason": "duplicate"}) == 7
    doc, = memory.list_active_local(memories, "alpha")
    assert doc["source"] == evidence["signals"][0]["source"]
    assert datetime.fromisoformat(doc["expires_at"]) - datetime.fromisoformat(evidence["terminal_at"]) == timedelta(days=30)
    lesson = memory.lesson_from_markdown(doc["text"], doc["source"])
    assert lesson and lesson["statement"] == "invalid_structured_result occurred under review on linux."
    memory.save(memories, "alpha", "corrected", doc["source"], doc["id"], 1)
    assert notify(None) == {"status": "no-new-lesson", "reason": "duplicate"}
    assert len(memory.history(memories, "alpha", doc["id"])) == 2
    memory.delete(memories, "alpha", doc["id"], 2)
    assert notify(None) == {"status": "no-new-lesson", "reason": "duplicate"}
    assert not memory.list_active_local(memories, "alpha")


@pytest.mark.parametrize("outcome", ["claim", "unsupported", "abstain", "uncited", "timeout", "over-budget", "drift", "source-replaced"])
def test_metered_reflection_selects_only_the_verified_fact_or_abstains(memories, outcome):
    from ergora.improvement import lessons
    from ergora.improvement.rsi_policy import ObserverBudget

    evidence = _lesson_observation(memories, ambiguous=True)
    budget = ObserverBudget.from_task(600, 1000, .2, .1)
    calls = []
    def recheck():
        return {**evidence, "verified": False} if outcome == "source-replaced" and calls else evidence
    def send(request):
        calls.append(request)
        if outcome == "timeout":
            raise TimeoutError("reply lost")
        if outcome == "drift":
            evidence["repo_scope"]["commit"] = "3" * 40
        if outcome == "unsupported":
            return {"tokens": 7, "response": {"evidence_sha256": request["evidence_sha256"], "claim": "Irreparable GPU damage."}}
        return {"tokens": 120 if outcome == "over-budget" else 7,
                "response": {"evidence_sha256": "b" * 64 if outcome == "uncited" else request["evidence_sha256"],
                             "selected_fact": None if outcome == "abstain" else request["signal"]["category"]}}
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: lessons.distill_lessons(memories, evidence, budget=budget, send=send, recheck=recheck), range(2)))
    request, = calls
    assert request["mode"] == "read-only" and request["snapshot"] == evidence["snapshot"]
    assert request["signal"]["source"] == evidence["signals"][0]["source"]
    assert request["response_contract"] == {"evidence_sha256": evidence["evidence_sha256"],
                                            "selected_fact": [evidence["signals"][0]["category"], None]}
    assert 0 < request["timeout_seconds"] <= 120 and request["max_total_tokens"] == 100
    assert sum(row["status"] == "recorded" for row in results) == (outcome == "claim")
    if outcome in {"abstain", "uncited", "unsupported", "timeout", "over-budget"}:
        assert all(row["reason"] == "synthesis-unconfirmed" for row in results)
    if outcome == "claim":
        assert lessons.distill_lessons(memories, evidence, budget=budget, send=send, recheck=recheck)["reason"] == "duplicate"
        assert len(calls) == 1
        assert next(r["card"]["text"] for r in results if "card" in r).endswith("invalid_structured_result occurred under review on linux.")
    if outcome in {"abstain", "uncited", "unsupported"}:
        marker, = memories.root.rglob("lesson-*.json")
        assert json.loads(marker.read_bytes())["tokens"] == 7 and budget.tokens == 93
    assert len(memory.list_active_local(memories, "alpha")) == (outcome == "claim")
    assert lessons.distill_lessons(memories, evidence, recheck=lambda: evidence, send=lambda _: pytest.fail("duplicate dispatch"))["status"] == "no-new-lesson"


def test_recall_charges_exact_utf8_bytes_and_reads_only_local_revisions(reme_memory, monkeypatch):
    from datetime import datetime

    from ergora.improvement import lessons

    state, _ = reme_memory
    def no_remote(*args, **kwargs):
        pytest.fail("local recall touched the mirror")
    monkeypatch.setattr(memory, "sync", no_remote)
    monkeypatch.setattr(memory, "_job", no_remote)
    evidence = _lesson_observation(state)
    doc = lessons.distill_lessons(state, evidence, recheck=lambda: evidence)["card"]
    scope = evidence["repo_scope"]
    def recall(**kwargs):
        return lessons.recall_lessons(state, "alpha", repo_scope=scope, **kwargs)
    first = recall()
    lesson = memory.lesson_from_markdown(doc["text"], doc["source"])
    assert lesson is not None
    statement = lesson["statement"]
    room = 4096 - (len(first["text"].encode()) - len(statement.encode()))
    replacement = "界" * (room // 3) + "x" * (room % 3)
    memory.save(state, "alpha", doc["text"].removesuffix(statement) + replacement, doc["source"], doc["id"], 1)
    exact = recall()
    assert exact["text"].startswith(lessons.HEADER) and exact["text"].endswith(replacement)
    assert len(exact["text"].encode()) == 4096 and exact["handles"][0]["revision"] == 2
    assert recall(max_bytes=4095)["text"] == "" and recall(limit=0)["handles"] == ()
    assert not recall(now=datetime.fromisoformat(doc["expires_at"]))["handles"]
    memory.delete(state, "alpha", doc["id"], 2)
    assert not recall()["text"]


def test_recall_ranks_scope_signature_relevance_and_recency_before_applying_limit(memories):
    from datetime import UTC, datetime, timedelta

    from ergora.improvement import lessons
    from ergora.storage.assets import canonical_sha256

    stamp = datetime.now(UTC)
    scope = _lesson_scope()
    rows = {}
    for name, hours, statement, signature, commit in [
        ("other", 0, "A different observation.", "unused", "1"),
        ("recent", 1, "The parser stalled.", "parse", "1"),
        ("older", 2, "The parser stalled.", "parse", "1"),
        ("relevant", 0, "The parser stalled.", "unused", "1"),
        ("broader", 0, "The parser stalled.", "parse", "2"),
    ]:
        digest = canonical_sha256(name)
        card = {"category": "failure_signature", "error_signature": signature, "evidence_sha256": digest, "run_id": name,
                "terminal_at": (stamp - timedelta(hours=hours)).isoformat(), "statement": statement,
                "repo_scope": {**scope, "commit": commit * 40, "verified_across_commits": commit == "2"}}
        rows[name] = memory.record_lesson_card(memories, "alpha", card, {"uri": f"runs/{name}", "revision": digest})["card"]
    result = lessons.recall_lessons(memories, "alpha", repo_scope=scope, goal="parser stalled", limit=100, now=stamp.isoformat())
    assert [h["sha256"] for h in result["handles"]] == [workflow_support.sha(rows[k]) for k in ("recent", "older", "relevant")]


@pytest.mark.parametrize("ambiguous", [False, True])
def test_distillation_requires_current_source_before_spending_or_saving(memories, ambiguous):
    from ergora.improvement import lessons

    evidence = _lesson_observation(memories, ambiguous=ambiguous)
    def no_send(_):
        pytest.fail("Stale source authorized synthesis")
    for recheck in (None, lambda: _lesson_observation(memories, ambiguous=ambiguous, fencing_epoch=2)):
        assert lessons.distill_lessons(memories, evidence, send=no_send, recheck=recheck) == {"status": "no-new-lesson", "reason": "snapshot-drift"}
    assert not memory.list_active_local(memories, "alpha")
    assert not list(memories.root.rglob("lesson-*.json"))


def test_mirror_recall_reads_committed_wal_and_leaves_closed_database_untouched(reme_memory, monkeypatch, tmp_path):
    from ergora.improvement import lessons

    state, _ = reme_memory
    monkeypatch.setattr(memory, "_job", lambda *args: pytest.fail("Recall contacted the mirror"))
    scope = _lesson_scope()
    def recall():
        return lessons.recall_lessons(state, "alpha", repo_scope=scope)["handles"]
    with state.connect() as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("BEGIN")
        writer.execute("SELECT count(*) FROM memories").fetchone()
        assert not recall()
        evidence = _lesson_observation(state)
        doc = lessons.distill_lessons(state, evidence, recheck=lambda: evidence)["card"]
        assert (state.root / "ergora.sqlite3-wal").stat().st_size > 0
        assert recall()[0]["revision"] == doc["revision"]
        orphaned = tmp_path / "recovered"
        orphaned.mkdir()
        for name in ("ergora.sqlite3", "ergora.sqlite3-wal"):
            (orphaned / name).write_bytes((state.root / name).read_bytes())
    snapshot = set(orphaned.iterdir())
    retained = lessons.recall_lessons(State(orphaned, read_only=True), "alpha", repo_scope=scope)
    assert retained["handles"] == recall()
    assert set(orphaned.iterdir()) == snapshot
    before = set(state.root.iterdir())
    assert not any(p.name.endswith(("-wal", "-shm")) for p in before)
    assert recall()[0]["revision"] == doc["revision"]
    assert set(state.root.iterdir()) == before


def test_recall_crlf_revision_preserves_original_digest_and_requires_exact_commit(memories):
    from ergora.improvement import lessons

    scope = {**_lesson_scope(), "verified_across_commits": True}
    evidence = _lesson_observation(memories, repo_scope=scope)
    doc = lessons.distill_lessons(memories, evidence, recheck=lambda: evidence)["card"]
    assert "verified_across_commits" not in doc["text"]
    _, header, body = doc["text"].split("---\n")
    metadata = json.loads(header)
    metadata["repo_scope"]["verified_across_commits"] = True
    historical = "\ufeff---\r\n" + json.dumps(metadata) + "\r\n---\r\n" + body
    revision = memory.save(memories, "alpha", historical, doc["source"], doc["id"], 1)
    handle, = lessons.recall_lessons(memories, "alpha", repo_scope=scope)["handles"]
    assert handle["revision"] == 2 and handle["sha256"] == workflow_support.sha(revision)
    assert not lessons.recall_lessons(memories, "alpha", repo_scope={**scope, "commit": "2" * 40})["handles"]

def test_ambiguous_synthesis_requires_owner_budget(memories):
    from ergora.improvement import lessons

    evidence = _lesson_observation(memories, ambiguous=True)
    result = lessons.distill_lessons(memories, evidence, recheck=lambda: evidence,
                                     send=lambda _: pytest.fail("Synthesis spent without an owner budget"))
    assert result == {"status": "no-new-lesson", "reason": "synthesis-required"}
    assert not list(memories.root.rglob("lesson-*.json"))
    assert not memory.list_active_local(memories, "alpha")


def test_lesson_insert_rechecks_run_after_waiting_for_a_writer(memories):
    from ergora.improvement import lessons

    evidence = _lesson_observation(memories)
    observed = threading.Event()

    def read():
        observed.set()
        return evidence

    with ThreadPoolExecutor(1) as pool:
        with memories.transaction() as db:
            db.execute("UPDATE autopilot_runs SET fencing_epoch=2 WHERE run_id='original'")
            pending = pool.submit(lessons.distill_lessons, memories, evidence, recheck=read)
            assert observed.wait(timeout=5)
        assert pending.result(timeout=5) == {"status": "no-new-lesson", "reason": "snapshot-drift"}
    assert not memory.list_active_local(memories, "alpha")


def _resolution_signal(scope, head="2" * 64):
    proof = {"head_commit": head, "workspace_artifact_uri": "workspace/ws-writer.md",
             "workspace_artifact_sha256": "a" * 64, "acceptance_command_sha256": "b" * 64, "review_attempt": "review"}
    return {"category": "verified_resolution", "base_commit": scope["commit"], "head_commit": head,
            "review_attempt": "review", "resolution_proof": proof, "diagnosis": "Workers hung", "resolution": "Abort verified",
            "source": {"uri": "runs/review/result.json", "revision": "c" * 64}}


def test_verified_resolution_preserves_review_source_in_shared_recall(memories, tmp_path):
    import hashlib

    from ergora.improvement import lessons, shared_cases

    scope = {**_lesson_scope(), "commit": "1" * 64}
    signal = _resolution_signal(scope)
    evidence = _lesson_observation(memories, terminal_status="completed", repo_scope=scope, signals=[signal])
    with memories.transaction() as db:
        db.execute("UPDATE autopilot_runs SET status='completed' WHERE run_id='original'")
    card = lessons.distill_lessons(memories, evidence, recheck=lambda: evidence)["card"]
    decoded = memory.lesson_from_markdown(card["text"], card["source"])
    assert decoded and decoded["resolution_proof"] == signal["resolution_proof"]
    assert scope["commit"] in decoded["statement"] and signal["head_commit"] in decoded["statement"]
    draft = tmp_path / "resolution.md"
    draft.write_text(shared_cases.lesson_draft(card), encoding="utf-8")
    library = tmp_path / "library"
    library.mkdir()
    digest = hashlib.sha256(draft.read_bytes()).hexdigest()
    record = shared_cases.publish(library, draft, expected_revision=0, sha256=digest)["record"]
    assert record["sources"] == [signal["source"]]
    shared, = shared_cases.applicable_lesson_cards(library, scope, memory.observation_time(None))
    assert shared[0] == decoded
    revision = shared_cases.lesson_draft(card, revision=2)
    for replacement in ("f"*64, "invalid"):
        draft.write_text(revision.replace("a"*64, replacement), encoding="utf-8")
        with pytest.raises(ValueError, match="original workspace evidence"):
            shared_cases.publish(library, draft, expected_revision=1, sha256=hashlib.sha256(draft.read_bytes()).hexdigest())
    memory.delete(memories, "alpha", card["id"], card["revision"])
    recalled = lessons.recall_lessons(memories, "alpha", repo_scope={**scope, "shared_library": str(library)})
    handle, = recalled["handles"]
    assert handle["uri"] == f"shared-case://{card['id']}/1" and handle["category"] == "verified_resolution"
    withdrawn = revision.removesuffix(card["text"]).replace('"status": "verified"', '"status": "withdrawn"')
    draft.write_text(withdrawn + "Retired.", encoding="utf-8")
    shared_cases.publish(library, draft, expected_revision=1, sha256=hashlib.sha256(draft.read_bytes()).hexdigest())
    draft.write_text(shared_cases.lesson_draft(card, revision=3), encoding="utf-8")
    shared_cases.publish(library, draft, expected_revision=2, sha256=hashlib.sha256(draft.read_bytes()).hexdigest())
    restored, = shared_cases.applicable_lesson_cards(library, scope, memory.observation_time(None))
    assert restored[0] == decoded


@pytest.mark.parametrize(("status", "head"), [("failed", "2" * 40), ("completed", "1" * 40), ("completed", "2" * 7)])
def test_resolution_requires_completed_change(memories, status, head):
    from ergora.improvement import lessons

    signal = _resolution_signal(_lesson_scope(), head)
    evidence = _lesson_observation(memories, terminal_status=status, signals=[signal])
    assert lessons.select_lesson_signal(evidence) == {"status": "no-new-lesson", "reason": "no-eligible-signal"}


def _record_resolution(state):
    from ergora.improvement import lessons

    signal = _resolution_signal(_lesson_scope())
    evidence = _lesson_observation(state, terminal_status="completed", signals=[signal])
    return lessons.distill_lessons(state, evidence, recheck=lambda: evidence)["card"]


def test_resolution_without_host_proof_is_not_recalled(memories, tmp_path):
    import hashlib

    from ergora.improvement import lessons, shared_cases

    doc = _record_resolution(memories)
    draft = shared_cases.lesson_draft(doc).removesuffix(doc["text"])
    _, header, body = doc["text"].split("---\n")
    metadata = json.loads(header)
    del metadata["resolution_proof"]
    historical = "---\n" + json.dumps(metadata) + "\n---\n" + body
    assert memory.lesson_from_markdown(historical, doc["source"]) is None
    doc["text"] = historical
    with memories.transaction() as db:
        db.execute("UPDATE memories SET document=? WHERE project='alpha' AND id=?", (json.dumps(doc), doc["id"]))
    assert memory.list_active_local(memories, "alpha") == [doc]
    assert not lessons.recall_lessons(memories, "alpha", repo_scope=_lesson_scope())["handles"]
    library = tmp_path / "library"
    library.mkdir()
    path = tmp_path / "legacy.md"
    path.write_text(draft + historical, encoding="utf-8")
    shared_cases.publish(library, path, expected_revision=0, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    assert not list(shared_cases.applicable_lesson_cards(library, _lesson_scope(), memory.observation_time(None)))
    scope = {**_lesson_scope(), "shared_library": str(library)}
    assert not lessons.recall_lessons(memories, "alpha", repo_scope=scope)["handles"]


@pytest.mark.parametrize(("key", "value"), [
    ("head_commit", "2"*12), ("head_commit", "1"*40), ("workspace_artifact_uri", "runs/report"),
    ("workspace_artifact_sha256", "x"*64), ("acceptance_command_sha256", "a"*63),
    ("review_attempt", "different"), ("review_attempt", "../review"), ("extra", True),
])
def test_resolution_rejects_inconsistent_provenance(memories, key, value):
    from ergora.improvement import lessons

    doc = _record_resolution(memories)
    _, header, body = doc["text"].split("---\n")
    metadata = json.loads(header)
    metadata["resolution_proof"][key] = value
    assert memory.lesson_from_markdown("---\n" + json.dumps(metadata) + "\n---\n" + body, doc["source"]) is None
    signal = _resolution_signal(_lesson_scope())
    signal["resolution_proof"][key] = value
    evidence = _lesson_observation(memories, terminal_status="completed", signals=[signal])
    assert lessons.select_lesson_signal(evidence)["reason"] == "no-eligible-signal"


def test_resolution_correction_preserves_original_proof(memories):
    from ergora.improvement import lessons

    doc = _record_resolution(memories)
    changed = doc["text"].replace("a"*64, "f"*64)
    assert changed != doc["text"]
    with pytest.raises(ValueError, match="original workspace evidence"):
        memory.save(memories, "alpha", changed, doc["source"], doc["id"], 1)
    corrected = doc["text"].replace("Workers hung", "Workers stalled")
    memory.save(memories, "alpha", corrected, doc["source"], doc["id"], 1)
    assert "Workers stalled" in lessons.recall_lessons(memories, "alpha", repo_scope=_lesson_scope())["text"]
    signal = {**_resolution_signal(_lesson_scope()), "base_commit": "3"*40}
    evidence = _lesson_observation(memories, terminal_status="completed", signals=[signal])
    assert lessons.select_lesson_signal(evidence)["reason"] == "no-eligible-signal"


def test_expired_insert_does_not_create_a_revision(memories):
    doc = _record_resolution(memories)
    card = memory.lesson_from_markdown(doc["text"], doc["source"])
    assert card
    outcome = memory.record_lesson_card(memories, "alpha", {**card, "run_id": "expired"}, doc["source"],
                                        expires_at="2000-01-01T00:00:00Z")
    assert outcome == {"status": "expired"}
    assert memory.list_active_local(memories, "alpha") == [doc]
