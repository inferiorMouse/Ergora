import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urljoin

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient
from fixtures.document_corrections_support import (
    consent as document_consent,
)
from fixtures.document_corrections_support import (
    make_document_project,
)
from fixtures.document_corrections_support import (
    proposal as document_proposal,
)

import ergora.configuration.projects as projects
import ergora.definitions.skills as skill_assets
import ergora.improvement.memory as memory
from ergora.interfaces.http.web import create_app
from ergora.storage.state import State


@pytest.fixture
def document_project(tmp_path):
    return make_document_project(tmp_path)


@pytest.fixture
def console(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    state = State(tmp_path / "data")
    projects.create(state, "demo", repo)
    projects.create(state, "other", repo)
    headers = {"Origin": "http://127.0.0.1:8977", "X-Ergora-Request": "1"}
    with TestClient(create_app(state.root), base_url="http://127.0.0.1:8977", headers=headers) as client:
        yield client, state, repo


def test_local_http_boundary_and_packaged_assets(console):
    client, state, repo = console
    index = client.get("/")
    assert index.status_code == 200 and "/assets/app.js" in index.text
    assert "script-src 'self'" in index.headers["content-security-policy"]
    pending = {"/assets/app.js"}
    seen = set()
    while pending:
        name = pending.pop()
        module = client.get(name)
        assert module.status_code == 200, name
        seen.add(name)
        imports = re.findall(r"""from\s+["'](\./[^"']+\.js)["']""", module.text)
        pending.update(urljoin(name, path) for path in imports if urljoin(name, path) not in seen)
    assert client.get("/api/projects/demo/training").status_code == 404
    assert client.get("/api/projects/demo/dashboard").json()["kernel_runs"] == []
    assert client.get("/assets/vendor/cytoscape.min.js").status_code == 200
    payload = {"id": "third", "repo": str(repo)}
    assert client.post("/api/projects", json=payload, headers={"X-Ergora-Request": ""}).status_code == 403
    assert client.post("/api/projects", json=payload, headers={"Origin": "https://attacker.example"}).status_code == 403
    assert client.get("/api/bootstrap", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get("/api/bootstrap", headers={"Host": "attacker.example", "Origin": "http://attacker.example"}).status_code == 400
    assert [item["id"] for item in client.get("/api/bootstrap").json()["projects"]] == ["demo", "other"]


def test_workflow_revision_impact_is_available_only_on_read_only_routes(console, tmp_path):
    from fixtures.workflow_support import EXAMPLES, definition, grant, leaf, ref, write_bundle

    from ergora.definitions import agents, workflows

    client, state, _ = console
    agent = agents.import_bundle(state, EXAMPLES / "agents/architecture-reviewer")
    document = definition("impact-root", [leaf("review", ref(agent, "agent"))])
    original = workflows.import_bundle(state, write_bundle(tmp_path / "impact-root", document))
    selection = {"schema_version": 1, "roots": [{"ref": ref(original, "workflow"), "grant": grant()}]}
    payload = {"base_digest": original["digest"], "definition": {**document, "version": "1.0.1"}, "impact": selection}
    index = state.root / "workflow-definitions/index.json"
    before = index.read_bytes()
    route = "/api/workflow-definitions/impact-root/1.0.0/revisions"
    observed = client.post(route + "/check", json=payload)
    assert observed.status_code == 200
    assert observed.json() == workflows.revise(state, "impact-root", "1.0.0", **payload)
    assert observed.json()["impact"]["roots"][0]["affected_paths"] == ["root"]
    assert client.post(route, json=payload).status_code == 422
    assert index.read_bytes() == before


def test_installation_profiles_match_cli_without_rewriting_projects(console):
    client, state, _ = console
    before = state.project("demo")
    observed = client.get("/api/installation-profiles")
    assert observed.status_code == 200
    result = subprocess.run([sys.executable, "-m", "ergora", "tools", "profiles"],
                            capture_output=True, text=True, encoding="utf-8", timeout=10)
    assert result.returncode == 0, result.stderr
    assert observed.json() == json.loads(result.stdout)
    assert state.project("demo") == before


@pytest.mark.parametrize("revision", [True, "1", 1.0])
def test_binding_rejects_coerced_http_revisions(console, revision):
    client, state, _ = console
    path = "/api/projects/demo/bindings/implementer"
    before = state.project("demo")
    binding = {"tool": "codex"}

    rejected = client.put(path, json={"binding": binding, "revision": revision})
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["detail"][0]["loc"] == ["body", "revision"]
    assert state.project("demo") == before
    assert client.put(path, json={"binding": binding, "revision": 1}).status_code == 200


def test_binding_revisions_and_cli_web_share_durable_state(console):
    client, state, repo = console
    path = "/api/projects/demo/bindings/implementer"
    binding = {"tool": "command", "argv": [sys.executable, "-c", "import sys;print(sys.stdin.read())"]}
    assert client.put(path, json={"binding": binding, "revision": 1}).status_code == 200
    assert client.put(path, json={"binding": binding, "revision": 1}).status_code == 400
    assert state.project("demo")["revision"] == 2
    result = client.post("/api/projects/demo/agent-runs", json={"role": "implementer", "prompt": "API fixture", "timeout": 5}).json()
    assert result["status"] == "succeeded"
    assert "API fixture" in Path(result["output"], "stdout.txt").read_text()
    preview = client.get(f"/api/projects/demo/agent-runs/{result['id']}/output").json()
    assert "API fixture" in preview["streams"]["stdout"]["text"]
    assert "native_history" not in preview
    unsupported = client.get(f"/api/projects/demo/agent-runs/{result['id']}/output?native_history=true").json()
    assert unsupported["native_history"]["available"] is False
    Path(result["output"], "stdout.txt").write_text("Z" * 70000)
    bounded = client.get(f"/api/projects/demo/agent-runs/{result['id']}/output").json()["streams"]["stdout"]
    assert len(bounded["text"]) == 65536 and bounded["truncated"]
    assert client.get(f"/api/projects/other/agent-runs/{result['id']}/output").status_code == 404
    assert client.get("/api/projects/other/dashboard").json()["agent_runs"] == []


def test_agent_lookup_status_for_missing_and_over_limit_sessions(console, monkeypatch):
    from ergora.agents.attempts import run_records
    from ergora.agents.sessions import session_records

    client, state, _ = console
    url = "/api/projects/demo/agent-sessions/"
    assert client.get(url + "missing").status_code == 404
    assert client.get("/api/projects/demo/agent-runs/missing/output").status_code == 404

    monkeypatch.setattr(session_records, "_MAX_SESSION_TURNS", 1)
    for ident in ("first", "second"):
        run_records._store(state, {"id": ident, "project": "demo", "session": {"id": "first"}})
    response = client.get(url + "first")
    assert response.status_code == 400
    assert "1-turn observation limit" in response.json()["error"]


def test_correction_suggestion_preference_http_and_cli_share_project_revision(console, capsys):
    import ergora.interfaces.cli as cli

    client, state, _ = console
    base = "/api/projects/demo"
    before = state.project("demo")
    assert client.get(base + "/configuration").json()["correction_suggestions"] == {"enabled": False, "source": "default"}
    assert state.project("demo") == before
    updated = client.put(base + "/correction-suggestions", json={"enabled": False, "revision": before["revision"]})
    assert updated.status_code == 200
    assert updated.json()["revision"] == before["revision"] + 1
    assert client.get(base + "/configuration").json()["correction_suggestions"] == {"enabled": False, "source": "project"}
    assert cli.main(["--home", str(state.root), "project", "correction-suggestions", "demo", "--enabled", "true",
                     "--revision", str(updated.json()["revision"])]) == 0
    assert json.loads(capsys.readouterr().out) == state.project("demo")
    assert client.get(base + "/configuration").json()["correction_suggestions"] == {"enabled": True, "source": "project"}
    current = state.project("demo")
    assert client.put(base + "/correction-suggestions", json={"enabled": False, "revision": before["revision"]}).status_code == 400
    for payload in ({"enabled": "false", "revision": current["revision"]}, {"enabled": 0, "revision": current["revision"]},
                    {"enabled": False, "revision": True}, {"enabled": False, "revision": str(current["revision"])},
                    {"enabled": False, "revision": current["revision"], "confirm": True}):
        assert client.put(base + "/correction-suggestions", json=payload).status_code == 422
    assert client.put(base + "/correction-suggestions", json={"enabled": False, "revision": current["revision"]},
                      headers={"X-Ergora-Request": ""}).status_code == 403
    assert state.project("demo") == current and state.project("other")["revision"] == before["revision"]


@pytest.mark.parametrize("action", ["apply", "withdraw"])
@pytest.mark.skipif(sys.platform != "linux", reason="Exact document replacement uses the Linux/WSL process and file owner")
def test_document_correction_http_reads_original_preview_and_observes_lost_decision(document_project, tmp_path, action, monkeypatch):
    from ergora.improvement import document_corrections

    state, repo, before = document_project
    value = document_proposal(state, tmp_path / "proposal")
    read_preview = document_corrections.get_preview
    preview_reads = []
    def tracked_preview(*args, **kwargs):
        preview_reads.append(args[2])
        return read_preview(*args, **kwargs)
    monkeypatch.setattr(document_corrections, "get_preview", tracked_preview)
    proposal_id = value["request"]["proposal_id"]
    headers = {"Origin": "http://127.0.0.1:8977", "X-Ergora-Request": "1"}
    with TestClient(create_app(state.root), base_url="http://127.0.0.1:8977", headers=headers) as client:
        url = f"/api/projects/demo/document-corrections/{proposal_id}"
        directory = state.root / "retrospectives" / "documents"
        original = {str(path.relative_to(directory)): path.read_bytes() for path in directory.rglob("*") if path.is_file()}
        for _ in range(2):
            observed = client.get(url)
            assert observed.status_code == 200
            assert observed.json()["preview"] is None and observed.json()["can_apply"] is True
            assert observed.json()["candidate_digest"] == value["candidate_digest"]
        assert preview_reads == []
        assert client.get(url + "/preview", params={"candidate_digest": value["candidate_digest"]}).json() == value
        assert client.get(url + "/preview", params={"candidate_digest": "0" * 64}).status_code == 400
        assert preview_reads == [proposal_id, proposal_id]
        for query in ({}, {"candidate_digest": "invalid"}):
            assert client.get(url + "/preview", params=query).status_code == 422
        assert client.get(url.replace(proposal_id, "0" * 32)).status_code == 400
        assert {str(path.relative_to(directory)): path.read_bytes() for path in directory.rglob("*") if path.is_file()} == original
        assert (repo / "AGENTS.md").read_bytes() == before
        consent = document_consent(value)
        for change in ({"confirm": "true"}, {"confirm": 1}, {"revision": True}, {"revision": "1"},
                       {"base_sha256": "invalid"}, {"preview": value}, {"path": "docs/guide.md"}, {"consent": "user approved"}):
            assert client.post(url + "/apply", json={**consent, **change}).status_code == 422
        for change in ({"confirm": False}, {"revision": consent["revision"] + 1}, {"candidate_digest": "0" * 64},
                       {"base_sha256": "0" * 64}, {"scope_sha256": "0" * 64}):
            assert client.post(url + "/apply", json={**consent, **change}).status_code == 400
        assert client.post(url + "/apply", json=consent, headers={"X-Ergora-Request": ""}).status_code == 403
        assert client.post(url + "/apply", json=consent, headers={"Origin": "https://other.example"}).status_code == 403
        for payload in ({"reason": ""}, {"reason": "   "}, {"reason": True}, {"reason": "task only", "confirm": True}):
            assert client.post(url + "/withdraw", json=payload).status_code == 422
        assert (repo / "AGENTS.md").read_bytes() == before
        assert client.get(url).json()["status"] == "ready"
        # Discard the mutation reply and recover exclusively through the original proposal ID.
        response = client.post(url + "/" + action, json=consent if action == "apply" else {"reason": "Use only for this task."})
        assert response.status_code == 200
        del response
        terminal = "applied" if action == "apply" else "withdrawn"
        before_status_reads = list(preview_reads)
        for _ in range(2):
            observed = client.get(url).json()
            assert observed["status"] == terminal and observed["can_apply"] is False
            assert observed["preview"] is None and observed["candidate_digest"] == value["candidate_digest"]
        assert preview_reads == before_status_reads
        expected = value["change"]["after"]["text"].encode("utf-8") if action == "apply" else before
        assert (repo / "AGENTS.md").read_bytes() == expected
        assert (repo / "docs/guide.md").read_bytes() == b"# Existing guide\nKeep the useful context."
        projects.create(state, "other", repo)
        assert client.get(url.replace("/demo/", "/other/")).status_code == 400
        assert client.get(url.replace("/demo/", "/other/") + "/preview", params={"candidate_digest": value["candidate_digest"]}).status_code == 400
        assert client.post(url.replace("/demo/", "/other/") + "/apply", json=consent).status_code == 400
        assert (repo / "AGENTS.md").read_bytes() == expected


def test_native_correction_http_first_reply_contains_preview_but_polling_is_light(native_correction_case, monkeypatch):
    from ergora.improvement import document_corrections

    state, repo, config, _, _ = native_correction_case
    headers = {"Origin": "http://127.0.0.1:8977", "X-Ergora-Request": "1"}
    with TestClient(create_app(state.root), base_url="http://127.0.0.1:8977", headers=headers) as client:
        base = "/api/projects/demo"
        response = client.post(base + "/agent-runs", json={"role": "implementer", "prompt": "A source-bound controlled correction.",
            "timeout": 10, "session_intent": "http-light-correction", "expected_revision": state.project("demo")["revision"],
            "codex_config": str(config)})
        assert response.status_code == 200
        run = response.json()
        preview = run["correction_suggestion"]["preview"]
        assert preview["change"]["before"]["text"] and preview["change"]["after"]["text"] and preview["change"]["diff"]
        proposal_id, digest = preview["request"]["proposal_id"], preview["candidate_digest"]
        url = base + "/document-corrections/" + proposal_id
        original = Path(run["result"]).read_bytes()
        assert client.get(url + "/preview", params={"candidate_digest": digest}).json() == preview

        def forbidden(*args, **kwargs):
            raise AssertionError("Light polling must not load the full preview or recompute proposal/Git material")

        with monkeypatch.context() as patch:
            for name in ("get_preview", "check_native", "_snapshot"):
                patch.setattr(document_corrections, name, forbidden)
            for _ in range(2):
                status = client.get(url).json()
                assert status["preview"] is None and status["candidate_digest"] == digest and status["can_apply"] is True
                session = client.get(base + "/agent-sessions/" + run["id"]).json()
                suggestion = session["turns"][0]["correction_suggestion"]
                assert suggestion["preview"] is None and suggestion["candidate_digest"] == digest
                recorded = client.get(base + "/agent-runs").json()[0]
                assert recorded["id"] == run["id"]
                if "correction_suggestion" in recorded:
                    assert recorded["correction_suggestion"]["preview"] is None
                    assert recorded["correction_suggestion"]["candidate_digest"] == digest
                output = client.get(base + "/agent-runs/" + run["id"] + "/output").json()
                assert output["result"]["text"].encode("utf-8") == original
                if "correction_suggestion" in output:
                    assert output["correction_suggestion"]["preview"] is None
            final = state.root / "runs" / (run["id"] + ".session-turn") / "final"
            final.rename(final.with_name("saved-final"))
            assert client.get(url).json()["can_apply"] is False
            changed = client.get(base + "/agent-sessions/" + run["id"]).json()
            assert changed["status"] == "unknown" and changed["turns"][0]["correction_suggestion"]["can_apply"] is False
        assert Path(run["result"]).read_bytes() == original
        assert len((repo / "native-calls.jsonl").read_text().splitlines()) == 1


def test_project_sessions_http_and_cli_preserve_exact_operation_inputs(console, tmp_path, monkeypatch, capsys):
    import ergora.agents.runs as agent_runs
    import ergora.interfaces.cli as cli
    from ergora.agents.sessions import continuations, session_dispatch, session_records

    client, state, _ = console
    calls = []
    root = {"id": "session-root", "project": "demo", "status": "succeeded", "session": {"id": "session-root"}}
    page = {"sessions": [{"id": root["id"], "birth_intent": "birth-once"}], "next_after": None}
    detail = {"id": root["id"], "turns": [root], "next_after": None}
    receipt = {"run_id": root["id"], "dispatch": "accepted", "run": root}
    stopped = {"run_id": "exact-turn", "stop_requested": True, "notification": "unconfirmed", "run": root}

    def start(control, project, role, prompt, timeout, skill_names, recall, template, **options):
        calls.append((control.root, project, role, prompt, timeout, skill_names, recall, template, options))
        return root

    def listing(control, project, **options):
        calls.append((control.root, project, options))
        return page

    def inspect(control, project, session, **options):
        calls.append((control.root, project, session, options))
        return detail

    def followup(control, project, session, parent, prompt, **options):
        calls.append((control.root, project, session, parent, prompt, options))
        return root

    def inspect_continuation(control, project, session, parent, intent):
        calls.append((control.root, project, session, parent, intent))
        return receipt

    def stop(control, project, session, run, **options):
        calls.append((control.root, project, session, run, options))
        return stopped

    monkeypatch.setattr(agent_runs, "run_agent", start)
    monkeypatch.setattr(session_records, "sessions", listing)
    monkeypatch.setattr(session_records, "inspect_session", inspect)
    monkeypatch.setattr(continuations, "continuation_receipt", inspect_continuation)
    monkeypatch.setattr(session_dispatch, "continue_session", followup)
    monkeypatch.setattr(session_dispatch, "stop_session", stop)
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Continue developing: café\n", encoding="utf-8")
    config = tmp_path / "native options.toml"
    payload = {"role": "implementer", "prompt": prompt.read_text(), "timeout": 71, "skills": ["original-skill"],
               "recall": "original memory", "template": "large-change", "session_intent": "birth-once",
               "expected_revision": 3, "codex_config": str(config)}
    base = "/api/projects/demo"
    prefix = ["--home", str(state.root), "workflow", "plumbing", "agent"]
    for intent, effort in (("birth-once", None), ("birth-with-effort", "persistent")):
        request = {**payload, "session_intent": intent}
        args = [*prefix, "run", "demo", "implementer", "--prompt", str(prompt), "--timeout", "71",
                "--skill", "original-skill", "--recall", "original memory", "--template", "large-change",
                "--session-intent", intent, "--revision", "3", "--codex-config", str(config)]
        if effort:
            request["effort"] = effort
            args.extend(["--effort", effort])
        assert client.post(base + "/agent-runs", json=request).json() == root
        initial = calls.pop()
        assert initial == (state.root, "demo", "implementer", prompt.read_text(), 71, ["original-skill"],
                           "original memory", "large-change", {"session_intent": intent, "expected_revision": 3,
                                                              "codex_config": config, "effort": effort})
        assert cli.main(args) == 0
        assert calls.pop() == initial and json.loads(capsys.readouterr().out) == root
    assert client.get(base + "/agent-sessions?after=2&limit=7&intent_id=birth-once").json() == page
    listing_call = calls.pop()
    assert listing_call == (state.root, "demo", {"after": 2, "limit": 7, "intent_id": "birth-once"})
    assert cli.main([*prefix, "sessions", "demo", "--after", "2", "--limit", "7", "--intent", "birth-once"]) == 0
    assert calls.pop() == listing_call and json.loads(capsys.readouterr().out) == page
    url = base + "/agent-sessions/session-root"
    assert client.get(url + "?after=1&limit=4").json() == detail
    inspect_call = calls.pop()
    assert inspect_call == (state.root, "demo", "session-root", {"after": 1, "limit": 4})
    assert cli.main([*prefix, "session", "demo", "session-root", "--after", "1", "--limit", "4"]) == 0
    assert calls.pop() == inspect_call and json.loads(capsys.readouterr().out) == detail
    continuation = {"parent_run_id": "exact-parent", "prompt": prompt.read_text(), "expected_revision": 3,
                    "intent_id": "continue-once", "timeout": 83}
    assert client.post(url + "/continue", json=continuation).json() == root
    followup_call = calls.pop()
    assert followup_call == (state.root, "demo", "session-root", "exact-parent", prompt.read_text(),
                             {"expected_revision": 3, "intent_id": "continue-once", "timeout": 83})
    assert cli.main([*prefix, "continue", "demo", "session-root", "--parent", "exact-parent", "--prompt", str(prompt), "--revision", "3", "--intent", "continue-once", "--timeout", "83"]) == 0
    assert calls.pop() == followup_call and json.loads(capsys.readouterr().out) == root
    assert client.get(url + "/continuations/continue-once", params={"parent_run_id": "exact-parent"}).json() == receipt
    receipt_call = calls.pop()
    assert receipt_call == (state.root, "demo", "session-root", "exact-parent", "continue-once")
    assert cli.main([*prefix, "continuation-receipt", "demo", "session-root", "--parent", "exact-parent", "--intent", "continue-once"]) == 0
    assert calls.pop() == receipt_call and json.loads(capsys.readouterr().out) == receipt
    assert client.post(url + "/stop", json={"run_id": "exact-turn", "intent_id": "stop-once"}).json() == stopped
    stop_call = calls.pop()
    assert stop_call == (state.root, "demo", "session-root", "exact-turn", {"intent_id": "stop-once"})
    assert cli.main([*prefix, "stop", "demo", "session-root", "--run", "exact-turn", "--intent", "stop-once"]) == 0
    assert calls.pop() == stop_call and json.loads(capsys.readouterr().out) == stopped

    # Transport validation cannot add execution authority or silently coerce revision/budget values.
    for change in ({"expected_revision": True}, {"timeout": "83"}, {"cwd": "/elsewhere"}, {"native_uuid": "external"},
                   {"effort": "persistent"}):
        assert client.post(url + "/continue", json={**continuation, **change}).status_code == 422
    assert client.get(base + "/agent-sessions?after=-1").status_code == 422
    assert client.post(url + "/stop", json={"run_id": "exact-turn", "intent_id": "stop-once"},
                       headers={"X-Ergora-Request": ""}).status_code == 403
    assert client.post(url + "/continue", json=continuation, headers={"Origin": "https://other.example"}).status_code == 403
    assert calls == []


@pytest.mark.skipif(sys.platform != "linux", reason="Persistent native turns use the Linux process owner")
def test_project_native_session_http_and_cli_share_original_development_chain(native_session_case, tmp_path):
    state, repo, config, _ = native_session_case
    revision = state.project("demo")["revision"]
    base = "/api/projects/demo/agent-sessions"
    headers = {"Origin": "http://127.0.0.1:8977", "X-Ergora-Request": "1"}
    with TestClient(create_app(state.root), base_url="http://127.0.0.1:8977", headers=headers) as client:
        rejected = client.post("/api/projects/demo/agent-runs", json={"role": "implementer", "prompt": "stale start",
            "timeout": 10, "session_intent": "rejected-birth", "expected_revision": revision - 1, "codex_config": str(config)})
        assert rejected.status_code == 400
        assert rejected.json() == {"error": "Session start requires the current project revision", "admission_rejected": True,
                                   "native_effect_started": False, "intent_id": "rejected-birth"}
        oversized = client.post("/api/projects/demo/agent-runs", json={"role": "implementer", "prompt": "X" * 1_000_001,
            "session_intent": "oversized-birth", "expected_revision": revision, "codex_config": str(config)})
        assert oversized.status_code == 400 and oversized.json()["admission_rejected"] is True
        assert oversized.json()["intent_id"] == "oversized-birth" and not oversized.json()["native_effect_started"]
        assert client.get(base, params={"intent_id": "rejected-birth"}).json()["sessions"] == []
        assert not (repo / "native-calls.jsonl").exists()
        # Discard the submitted call's reply and recover only by its exact original birth intent.
        response = client.post("/api/projects/demo/agent-runs", json={"role": "implementer", "prompt": "HTTP first change",
            "timeout": 10, "session_intent": "http-birth", "expected_revision": revision, "codex_config": str(config)})
        assert response.status_code == 200
        del response
        observed = client.get(base, params={"intent_id": "http-birth"}).json()
        assert len(observed["sessions"]) == 1 and observed["next_after"] is None
        session = observed["sessions"][0]
        assert session["birth_intent"] == "http-birth" and session["sandbox"] == "workspace-write"
        assert session["can_continue"] and (repo / "turn-1.txt").read_text() == "HTTP first change"
        assert client.get(base, params={"intent_id": "unrelated-birth"}).json()["sessions"] == []
        assert client.get(base.replace("/demo/", "/other/")).status_code == 400
        continuation_url = f"{base}/{session['id']}/continuations/http-next"
        parent = {"parent_run_id": session["latest_run"]}
        assert client.get(continuation_url, params=parent).json()["dispatch"] == "unrecorded"
        response = client.post(f"{base}/{session['id']}/continue", json={**parent, "prompt": "HTTP second change",
            "expected_revision": revision, "intent_id": "http-next", "timeout": 10})
        assert response.status_code == 200
        del response
        receipt = client.get(continuation_url, params=parent).json()
        assert receipt["dispatch"] == "accepted" and receipt["intent_id"] == "http-next"
        assert receipt["native_start"]["status"] == "started"
        assert client.get(continuation_url, params={"parent_run_id": "another-parent"}).status_code == 400
        second = receipt["run"]
        assert second["status"] == "succeeded", second
        assert second["session"]["parent_run"] == session["latest_run"]
        assert second["formal_execution_authorized"] is False
        prompt = tmp_path / "third.md"
        prompt.write_text("CLI third change")
        process = subprocess.run([sys.executable, "-m", "ergora", "--home", str(state.root), "workflow", "plumbing", "agent", "continue", "demo",
            session["id"], "--parent", second["id"], "--prompt", str(prompt), "--revision", str(revision),
            "--intent", "cli-third", "--timeout", "10"], capture_output=True, text=True, timeout=20)
        assert process.returncode == 0, process.stderr
        third = json.loads(process.stdout)
        assert third["status"] == "succeeded", third
        first_page = client.get(f"{base}/{session['id']}?limit=2").json()
        final_page = client.get(f"{base}/{session['id']}?after={first_page['next_after']}&limit=2").json()
        assert [turn["session"]["ordinal"] for turn in first_page["turns"] + final_page["turns"]] == [0, 1, 2]
        assert final_page["next_after"] is None and final_page["latest_run"] == third["id"]
        output = client.get(f"/api/projects/demo/agent-runs/{third['id']}/output").json()
        assert output["result"]["available"] and output["result"]["text"] == "fixture-original turn 3"
        assert output["result"]["sha256"] == third["result_sha256"]
        assert (repo / "turn-2.txt").read_text() == "HTTP second change"
        assert (repo / "turn-3.txt").read_text() == "CLI third change"
        calls = [json.loads(line) for line in (repo / "native-calls.jsonl").read_text().splitlines()]
        assert len(calls) == 3 and len({call["id"] for call in calls}) == 1
        assert len({call["home"] for call in calls}) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="Native archive reads admit Linux/WSL2")
def test_native_history_http_and_cli_read_the_same_saved_run_without_mutating_it(console):
    client, state, _ = console
    run_id = "saved-harness-run"
    protocol = state.root / "runs" / (run_id + ".protocol")
    cwd = state.root / "runs" / (run_id + ".cwd")
    home = protocol / "native-home"
    archive = home / "sessions/project/native-session/session.v4.jsonl"
    archive.parent.mkdir(parents=True)
    identity = {"home": str(home), "session_id": "native-session", "profile": "sdk-minimal"}
    (protocol / "native-identity.json").write_text(json.dumps(identity))
    raw = (json.dumps({"version": 4, "id": "native-session", "cwd": str(cwd)}) + "\n" +
           json.dumps({"text": "保存的回复🙂" * 30}, ensure_ascii=False) + "\n").encode()
    archive.write_bytes(raw)
    document = {"id": run_id, "project": "demo", "status": "succeeded", "binding": {"tool": "deepseek-harness"}}
    encoded = json.dumps(document)
    with state.connect() as db:
        db.execute("INSERT INTO agent_runs VALUES (?, ?, ?)", (run_id, "demo", encoded))
    url = f"/api/projects/demo/agent-runs/{run_id}/output"
    first = client.get(url, params={"native_history": True, "history_limit": 255})
    assert first.status_code == 200
    page = first.json()["native_history"]
    assert page["next_offset"] is not None
    args = [sys.executable, "-m", "ergora", "--home", str(state.root), "workflow", "plumbing", "agent", "output", "demo", run_id,
            "--native-history", "--history-limit", "255"]
    result = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == first.json()
    assert client.get(url, params={"native_history": True, "history_offset": page["next_offset"]}).status_code == 400
    cursor = {"native_history": True, "history_offset": page["next_offset"], "history_limit": 255,
              "history_revision": page["revision"]}
    following = client.get(url, params=cursor)
    assert following.status_code == 200 and following.json()["native_history"]["offset"] == page["next_offset"]
    assert client.get(url.replace("/demo/", "/other/"), params=cursor).status_code == 404
    assert archive.read_bytes() == raw
    with state.connect() as db:
        assert db.execute("SELECT document FROM agent_runs WHERE id=?", (run_id,)).fetchone()[0] == encoded


@pytest.mark.parametrize(("operation", "field", "revision"), [
    ("create", "revision", False),
    ("update", "revision", "1"),
    ("delete", "revision", True),
    ("restore", "revision", 1.0),
    ("restore", "from_revision", True),
])
def test_memory_rejects_coerced_http_revisions(console, operation, field, revision):
    client, state, _ = console
    base = "/api/projects/demo/memories"
    payload = {"text": "Original observation", "source": {"uri": "manual:fixture", "revision": "v1"}}
    method = "POST"
    url = base
    if operation == "create":
        body = {**payload, "revision": 0}
    else:
        created = client.post(base, json=payload).json()
        if operation == "update":
            body = {**payload, "id": created["id"], "revision": 1}
        elif operation == "delete":
            method, url = "DELETE", f"{base}/{created['id']}"
            body = {"revision": 1}
        else:
            url = f"{base}/{created['id']}/restore"
            body = {"revision": 1, "from_revision": 1}
    before = memory.records(state, "demo")
    rejected = client.request(method, url, json={**body, field: revision})
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["detail"][0]["loc"] == ["body", field]
    assert memory.records(state, "demo") == before
    assert client.request(method, url, json=body).status_code == 200


def test_memory_provenance_search_conflict_and_restore(console):
    client, state, _ = console
    base = "/api/projects/demo/memories"
    payload = {"text": '<img src=x onerror="alert(1)"> observed text', "source": {"uri": "manual:fixture", "revision": "v1"}}
    created = client.post(base, json=payload).json()
    assert memory.records(State(state.root), "demo")[0]["text"] == payload["text"]
    memory.save(state, "demo", "Corrected observation", payload["source"], created["id"], 1)
    assert client.post(base, json={**payload, "id": created["id"], "revision": 1}).status_code == 400
    restored = client.post(f"{base}/{created['id']}/restore", json={"from_revision": 1, "revision": 2}).json()
    assert restored["revision"] == 3 and restored["text"] == payload["text"]
    searched = client.get("/api/projects/demo/memory-search", params={"query": "observed"}).json()
    assert searched["results"][0]["id"] == created["id"]
    assert client.get("/api/projects/other/dashboard").json()["memories"] == []
    assert client.request("DELETE", f"{base}/{created['id']}", json={"revision": 3}).status_code == 200
    expired = client.post(base, json={**payload, "expires_at": "2001-01-01T08:00:00+08:00"}).json()
    assert client.get("/api/projects/demo/dashboard").json()["memories"] == []
    catalog = client.get("/api/projects/demo/memory-catalog").json()
    assert catalog["records"][0] == {"record": expired, "validity": "expired"} and catalog["observed_at"]
    corrected = client.post(base, json={**payload, "id": expired["id"], "revision": 1}).json()
    assert corrected["expires_at"] == expired["expires_at"]
    renewed = client.post(base, json={**payload, "id": expired["id"], "revision": 2, "expires_at": None}).json()
    assert "expires_at" not in renewed
    assert client.get("/api/projects/demo/memory-search", params={"query": "observed"}).json()["results"] == [renewed]


def test_template_roles_and_structured_agent_selection(console):
    import ergora.agents.attempts.invocation as agents
    client, state, repo = console
    bootstrap = client.get("/api/bootstrap").json()
    assert bootstrap["layers"]["reviewer"]["requires"] == ["independent-candidate-review"]
    command = next(item for item in bootstrap["tools"]["reviewer"] if item["tool"] == "command")
    assert command["configuration"]["properties"]["capabilities"]["default"] == ["independent-candidate-review"]
    assert command["configuration"]["required"] == ["tool", "argv"]
    assert set(bootstrap["agent_contracts"]) == set(bootstrap["templates"])
    binding = {"tool": "command", "argv": [sys.executable, str(Path(__file__).parent / "fixtures/stage_agent.py")],
               "protocol": "stage-json", "capabilities": agents.ROLE_CAPABILITIES["experiment-planner"]}
    path = "/api/projects/demo/bindings/experiment-planner"
    assert client.put(path, json={"binding": binding, "revision": 1}).status_code == 200
    response = client.post("/api/projects/demo/agent-runs", json={"role": "experiment-planner", "template": "training-optimization", "prompt": "Propose an experiment"})
    result = response.json()
    assert result["status"] == "succeeded"
    assert set(json.loads(Path(result["result"]).read_text())["artifacts"]) == {"hypothesis", "experiment-proposal"}
    assert client.post("/api/projects/demo/agent-runs", json={"role": "verifier", "prompt": "Bypass trusted checks"}).status_code == 400
    assert client.post("/api/projects/demo/kernel-runs", json={"action": "plan"}).status_code == 400


def test_skill_evidence_and_adoption_use_existing_business_gate(console, tmp_path):
    client, state, repo = console
    directory = tmp_path / "api-skill"
    directory.mkdir()
    baseline_text = "---\nname: api-skill\ndescription: API fixture\n---\nBASELINE\n"
    directory.joinpath("SKILL.md").write_text(baseline_text)
    baseline = client.post("/api/projects/demo/skills/import", json={"directory": str(directory)}).json()
    directory.joinpath("SKILL.md").write_text(baseline_text.replace("BASELINE", "IMPROVED"))
    candidate = client.post("/api/projects/demo/skills/import", json={"directory": str(directory), "hypothesis": "Measured fixture gain"}).json()
    diff = client.get("/api/projects/demo/skills/diff", params={"baseline": baseline["digest"], "candidate": candidate["digest"]}).json()
    assert "+IMPROVED" in diff["diff"] and diff["changed_files"] == ["SKILL.md"]
    evaluator = repo / "evaluate.py"
    evaluator.write_text('import json,sys,pathlib\nr=json.load(sys.stdin)\ns=.9 if "IMPROVED" in pathlib.Path(r["skill_dir"],"SKILL.md").read_text() else .5\nprint(json.dumps({"score":s,"passed":True,"cost":0,"feedback":"fixture"}))\n')
    manifest = {"schema_version": 1, "evaluator_argv": [sys.executable, str(evaluator)], "evaluator_files": [str(evaluator)], "timeout_seconds": 5, "minimum_gain": .1, "max_reported_cost": 1, "cases": [{"id": split, "split": split, "input": {"task": split}} for split in ("train", "validation", "holdout")]}
    suite = client.post("/api/projects/demo/evaluations/suites", json=manifest).json()
    runs = [client.post("/api/projects/demo/evaluations/run", json={"digest": digest, "suite": suite["digest"]}).json() for digest in (baseline["digest"], candidate["digest"])]
    comparison = client.get("/api/projects/demo/evaluations/compare", params={"baseline": runs[0]["id"], "candidate": runs[1]["id"]}).json()
    assert comparison["eligible"]
    payload = {"baseline_run": runs[0]["id"], "candidate_run": runs[1]["id"], "revision": 1, "reason": "Reviewed API fixture evidence"}
    assert client.post("/api/projects/demo/skills/adopt", json=payload).status_code == 200
    assert skill_assets.versions(State(state.root), "demo")["active"][0]["digest"] == candidate["digest"]
    assert client.post("/api/projects/demo/skills/adopt", json=payload).status_code == 400


@pytest.mark.parametrize("clean_exit", [False, True])
def test_reported_cost_failure_http_cli_and_dashboard_retain_subtotal(console, tmp_path, monkeypatch, capsys, clean_exit):
    import ergora.improvement.evaluation as evaluation
    from ergora.interfaces.cli import main

    client, state, repo = console
    source = tmp_path / "accounting-skill"
    source.mkdir()
    (source / "SKILL.md").write_text("---\nname: accounting-skill\ndescription: Cost reporting fixture\n---\nEvidence\n")
    baseline = client.post("/api/projects/demo/skills/import", json={"directory": str(source)}).json()
    evaluator = repo / "accounting.py"
    evaluator.write_text("raise AssertionError('This source fixture must use its in-process port')\n")
    manifest = {"schema_version": 1, "evaluator_argv": [sys.executable, str(evaluator)], "evaluator_files": [str(evaluator)],
                "timeout_seconds": 5, "minimum_gain": .1, "max_reported_cost": 1,
                "cases": [{"id": split, "split": split, "input": {"task": split}} for split in ("train", "validation", "holdout")]}
    suite = client.post("/api/projects/demo/evaluations/suites", json=manifest).json()
    calls = []

    def process(argv, cwd, output, *args, **kwargs):
        calls.append(output)
        output.mkdir(parents=True)
        if output.name == "train":
            payload = {"score": 1, "passed": True, "cost": .25, "feedback": "Port fixture"}
        else:
            assert output.name == "validation", "No holdout call may follow an unevaluable result"
            payload = {"outcome": "unevaluable", "cost": .375, "feedback": "No score"}
        succeeded = output.name == "train" or clean_exit
        (output / "stdout.txt").write_text(json.dumps(payload))
        return {"status": "succeeded" if succeeded else "failed", "returncode": 0 if succeeded else 2,
                "output": str(output)}

    monkeypatch.setattr(evaluation.processes, "run", process)
    result = client.post("/api/projects/demo/evaluations/run", json={"digest": baseline["digest"], "suite": suite["digest"]}).json()
    subtotal = .625 if clean_exit else .25
    assert result["status"] == "failed" and result["reported_cost"] == subtotal
    assert result["reported_cost_complete"] is clean_exit and len(result["cases"]) == 2
    row = result["cases"][-1]
    assert {"score", "passed"}.isdisjoint(row)
    if clean_exit:
        assert row["outcome"] == "unevaluable" and row["cost"] == .375 and row["returncode"] == 0
    else:
        assert {"outcome", "cost"}.isdisjoint(row) and row["returncode"] == 2
    assert main(["--home", str(state.root), "workflow", "plumbing", "evaluation", "show", "demo", result["id"]]) == 0
    assert json.loads(capsys.readouterr().out) == result
    observed = client.get("/api/projects/demo/dashboard").json()["evaluations"]["runs"]
    assert observed == [result] and len(calls) == 2
    if clean_exit:
        assert main(["--home", str(state.root), "workflow", "plumbing", "evaluation", "run", "demo", baseline["digest"], "--suite", suite["digest"]]) == 1
        run = json.loads(capsys.readouterr().out)
        assert run["status"] == "failed" and run["reported_cost"] == subtotal and run["reported_cost_complete"] is True
        assert run["cases"][-1]["outcome"] == "unevaluable" and len(calls) == 4


@pytest.mark.skipif(sys.platform != "linux", reason="mini driver explicitly requires Linux/bash")
def test_slow_optional_mini_probe_keeps_dashboard_repairable(console, tmp_path):
    client, state, _ = console
    slow = tmp_path / "slow-python"
    slow.write_text(f"#!{sys.executable}\nimport time;time.sleep(8)\n")
    slow.chmod(0o700)
    path = "/api/projects/demo/bindings/implementer"
    binding = {"tool": "mini-swe-agent", "model": "provider/model", "python": str(slow)}
    assert client.put(path, json={"binding": binding, "revision": 1}).status_code == 200
    response = client.get("/api/projects/demo/dashboard")
    assert response.status_code == 200
    check = next(item for item in response.json()["tools"]["checks"] if item["layer"] == "implementer")
    assert check["installed"] is False
    assert client.put(path, json={"binding": {"tool": "codex"}, "revision": 2}).status_code == 200


def test_loopback_auth_token_protects_console_and_api(tmp_path):
    from fastapi.testclient import TestClient

    from ergora.interfaces.http.web import create_app, prepare_serve_token

    token, token_file = prepare_serve_token(tmp_path / "home")
    assert token_file.read_text(encoding="utf-8").strip() == token
    if os.name != "nt":
        assert (token_file.stat().st_mode & 0o777) == 0o600

    client = TestClient(create_app(tmp_path / "home", auth_token=token), base_url="http://127.0.0.1")
    assert client.get("/").status_code == 401
    assert client.get("/api/bootstrap").status_code == 401
    assert client.get("/api/bootstrap", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/bootstrap", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert client.get("/?token=wrong", follow_redirects=False).status_code == 401
    boot = client.get(f"/?token={token}", follow_redirects=False)
    assert boot.status_code == 302 and boot.headers["location"] == "/"
    assert client.get("/api/bootstrap").status_code == 200
    other_home = tmp_path / "other-home"
    other_token, _ = prepare_serve_token(other_home)
    with TestClient(create_app(other_home, auth_token=other_token), base_url="http://127.0.0.1:8978",
                    cookies=client.cookies.jar) as other:
        assert other.get(f"/?token={other_token}").status_code == 200
        assert other.get("/api/bootstrap").status_code == 200
    assert client.get("/api/bootstrap").status_code == 200


@pytest.mark.parametrize(("route", "service", "body", "limits", "budget_offset"), [
    pytest.param("research-runs", "ergora.improvement.research.run", {"urls": ["https://example.invalid/source"]},
                 {"max_bytes": (1_000_000, 10_000_000), "timeout": (30, 300)}, 1, id="research"),
    pytest.param("kernel-runs", "ergora.improvement.kernel.create", {}, {"timeout": (30, 1)}, 1, id="kernel-create"),
    pytest.param("kernel-runs/fixture", "ergora.improvement.kernel.operate", {"action": "run"},
                 {"timeout": (30, 86400)}, 2, id="kernel-operate"),
])
def test_http_execution_budgets_require_json_integers(console, monkeypatch, route, service, body, limits, budget_offset):
    client, state, _ = console
    accepted = []

    def observe_call(application_state, project_id, *args, public_binding=None):
        assert application_state.root == state.root and project_id == "demo"
        if route == "research-runs":
            assert public_binding is not None and public_binding["tool"] == "urls"
            accepted.append((args[1].max_bytes, args[1].timeout))
        else:
            accepted.append(args[budget_offset:budget_offset + len(limits)])
        return {"status": "fixture"}

    monkeypatch.setattr(service, observe_call)
    path = f"/api/projects/demo/{route}"
    results = []
    for field, (_, limit) in limits.items():
        for invalid in (True, str(limit), float(limit)):
            response = client.post(path, json={**body, field: invalid})
            results.append((field, invalid, response.status_code))
            if response.status_code == 422:
                assert response.json()["detail"][0]["loc"] == ["body", field]
    assert all(status == 422 for _, _, status in results), results
    assert accepted == []

    explicit = {field: limit for field, (_, limit) in limits.items()}
    assert client.post(path, json=body).status_code == 200
    assert client.post(path, json={**body, **explicit}).status_code == 200
    assert accepted == [tuple(default for default, _ in limits.values()), tuple(explicit.values())]


def test_http_rejects_oversized_content_length_and_private_research_by_default(console):
    client, _, _ = console
    oversized = client.post(
        "/api/projects",
        content=b"{}",
        headers={"Content-Type": "application/json", "X-Ergora-Request": "1", "Content-Length": "5000001"},
    )
    assert oversized.status_code == 413
    refused = client.post(
        "/api/projects/demo/research-runs",
        json={"urls": ["http://127.0.0.1:9/page"], "allow_private": True},
        headers={"X-Ergora-Request": "1"},
    )
    assert refused.status_code == 400
    assert "opt-in" in refused.json()["error"]


def test_storage_assets_atomic_write_and_nofollow_read(tmp_path):
    from ergora.storage.assets import canonical_sha256, read_regular_bytes, write_atomic_bytes

    target = tmp_path / "record.json"
    write_atomic_bytes(target, b'{"ok":true}', mode=0o600, exclusive=True)
    assert read_regular_bytes(target, max_bytes=64) == b'{"ok":true}'
    with pytest.raises(FileExistsError):
        write_atomic_bytes(target, b'{"ok":false}', exclusive=True)
    assert canonical_sha256({"b": 2, "a": 1}) == canonical_sha256({"a": 1, "b": 2})
    if os.name != "nt":
        link = tmp_path / "link.json"
        link.symlink_to(target)
        with pytest.raises(ValueError, match="symlink"):
            read_regular_bytes(link)
        fifo = tmp_path / "pipe.fifo"
        os.mkfifo(fifo)
        with pytest.raises(ValueError, match="regular file"):
            read_regular_bytes(fifo)
        from ergora.storage.assets import inventory_tree

        fifo_dir = tmp_path / "fifo-bundle"
        fifo_dir.mkdir()
        os.mkfifo(fifo_dir / "pipe.fifo")
        with pytest.raises(ValueError, match="special files"):
            inventory_tree(fifo_dir)


def test_web_hardening_blank_token_security_headers_lock_conflict_and_handoff_cleanup(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from ergora.interfaces.http.web import create_app, prepare_serve_token

    for blank in ("", "   "):
        with pytest.raises(ValueError, match="non-empty"):
            create_app(tmp_path / "home", auth_token=blank)

    token, _ = prepare_serve_token(tmp_path / "home")
    auth_client = TestClient(create_app(tmp_path / "home", auth_token=token), base_url="http://127.0.0.1")
    unauth = auth_client.get("/api/bootstrap")
    assert unauth.status_code == 401
    assert unauth.headers["x-content-type-options"] == "nosniff"
    assert unauth.headers["x-frame-options"] == "DENY"

    forbidden = auth_client.post(
        "/api/projects",
        json={"id": "demo", "repo": str(tmp_path)},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert forbidden.status_code == 403
    assert forbidden.headers["x-content-type-options"] == "nosniff"
    assert forbidden.headers["x-frame-options"] == "DENY"

    app = create_app(tmp_path / "home2")
    import ergora.interfaces.http.web as web_mod

    monkeypatch.setattr(web_mod.projects, "list_projects", lambda state: (_ for _ in ()).throw(BlockingIOError("busy")))
    conflict_client = TestClient(app, base_url="http://127.0.0.1")
    conflict = conflict_client.get("/api/bootstrap")
    assert conflict.status_code == 409
    assert "busy" in conflict.json()["error"]
    assert conflict.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("policy", [
    {"allow_private": True},
    {"proxy_mode": "explicit", "proxy_url": "http://127.0.0.1:8080"},
    {"proxy_mode": "explicit", "proxy_url": "http://[::1]/"},
    {"proxy_mode": "explicit", "proxy_url": "http://gateway.internal/"},
])
def test_http_research_rejects_private_binding_on_write_and_run(console, policy):
    client, state, _ = console
    binding = {"tool": "urls", **policy}
    response = client.put("/api/projects/demo/bindings/research", json={"binding": binding, "revision": 1})
    assert response.status_code == 400 and "opt-in" in response.json()["error"]
    assert state.project("demo")["revision"] == 1
    projects.bind(state, "demo", "research", binding, 1)
    response = client.post("/api/projects/demo/research-runs", json={"urls": ["https://public.invalid/"]})
    assert response.status_code == 400 and "opt-in" in response.json()["error"]
    with state.connect() as db:
        assert db.execute("SELECT count(*) FROM research_runs").fetchone()[0] == 0


def test_http_research_proxy_requires_only_public_dns_answers(console, monkeypatch):
    import socket

    client, state, _ = console
    binding = {"tool": "urls", "proxy_mode": "explicit", "proxy_url": "http://proxy.example/",
               "allowed_hosts": ["public.invalid"]}
    answers = ["8.8.8.8", "10.0.0.5"]
    original = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host != "proxy.example":
            return original(host, port, *args, **kwargs)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in answers]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    path = "/api/projects/demo/bindings/research"
    payload = {"binding": binding, "revision": 1}
    resp = client.put(path, json=payload)
    assert resp.status_code == 400 and "opt-in" in resp.json()["error"]
    answers.pop()
    assert client.put(path, json=payload).status_code == 200
    assert state.project("demo")["bindings"]["research"] == binding
    answers.append("192.168.1.1")
    resp = client.post("/api/projects/demo/research-runs", json={"urls": ["https://public.invalid/"]})
    assert resp.status_code == 400 and "opt-in" in resp.json()["error"]
    resp = client.post("/api/projects/demo/doctor", json={})
    assert resp.status_code == 400 and "opt-in" in resp.json()["error"]


def test_http_private_research_registration_requires_server_opt_in(console):
    client, state, _ = console
    binding = {"tool": "urls", "allow_private": True}
    body = {"definition": {"bindings": {"research": binding}}, "revision": 1}
    for path, extra in (("project-registrations", {}), ("project-registration-imports", {"preview_sha256": "a" * 64})):
        response = client.post(f"/api/{path}", json={**body, **extra})
        assert response.status_code == 400 and "opt-in" in response.json()["error"]
    headers = {"Origin": "http://127.0.0.1:8977", "X-Ergora-Request": "1"}
    with TestClient(create_app(state.root, allow_private_research=True), base_url=headers["Origin"], headers=headers) as enabled:
        result = enabled.put("/api/projects/demo/bindings/research", json={"binding": binding, "revision": 1})
        assert result.status_code == 200 and result.json()["bindings"]["research"] == binding


@pytest.mark.parametrize("bypass", [False, True])
def test_search_endpoint_private_dns_rejected_on_binding_and_probe(console, monkeypatch, bypass):
    import socket

    client, state, _ = console
    binding: dict[str, str | list[str]] = {"tool": "search-endpoint", "endpoint": "https://search.example/query"}
    if bypass:
        binding.update(proxy_mode="explicit", proxy_url="http://proxy.example", no_proxy=["search.example"])
    lookups = []

    def resolve(host, port, **kwargs):
        lookups.append((host, port))
        ip = "8.8.8.8" if host == "proxy.example" else "169.254.1.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    resp = client.put("/api/projects/demo/bindings/research", json={"binding": binding, "revision": 1})
    assert resp.status_code == 400 and "opt-in" in resp.json()["error"]
    projects.bind(state, "demo", "research", binding, 1)
    resp = client.post("/api/projects/demo/doctor", json={})
    assert resp.status_code == 400 and "opt-in" in resp.json()["error"]
    expected = [("proxy.example", 80)] if bypass else []
    assert lookups == [*expected, ("search.example", 443)] * 2


@pytest.mark.parametrize("proxy", [False, True])
def test_search_doctor_dials_only_validated_literal(console, monkeypatch, proxy):
    import socket
    from unittest.mock import Mock

    from ergora.runtime.process import processes

    client, state, _ = console
    binding = {"tool": "search-endpoint", "endpoint": "https://search.example/query"}
    if proxy:
        binding.update(proxy_mode="explicit", proxy_url="http://proxy.example:8080")
    projects.bind(state, "demo", "research", binding, 1)
    host, port = ("proxy.example", 8080) if proxy else ("search.example", 443)
    lookup = Mock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))])
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    commands = []

    def probe(argv, repo, output, timeout):
        if argv[:2] == [sys.executable, "-c"]:
            commands.append(argv)
            harness = """
import socket
def deny_lookup(*args, **kwargs):
    raise AssertionError("unexpected DNS lookup")
def connect(sock, address):
    assert sock.family == socket.AF_INET
    print(*address)
socket.getaddrinfo = deny_lookup
socket.socket.connect = connect
"""
            child = subprocess.run([*argv[:2], harness + argv[2], *argv[3:]], check=True, text=True,
                                   capture_output=True, timeout=5)
            assert child.stdout.strip() == f"8.8.8.8 {port}"
            return {"status": "succeeded"}
        return {"status": "failed"}

    monkeypatch.setattr(processes, "run", probe)
    resp = client.post("/api/projects/demo/doctor", json={})
    assert resp.status_code == 200
    lookup.assert_called_once_with(host, port, type=socket.SOCK_STREAM)
    assert len(commands) == 1
    check = next(row for row in resp.json()["checks"] if row["layer"] == "research")
    assert check["connectivity"] == "tcp_reachable"


def test_search_doctor_bounds_slow_dns_and_falls_back_across_validated_addresses(console, monkeypatch):
    import socket
    import time

    from ergora.runtime.process import processes

    client, state, _ = console
    binding = {"tool": "search-endpoint", "endpoint": "https://search.example/query"}
    projects.bind(state, "demo", "research", binding, 1)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: (time.sleep(1.6), [])[1])
    started = time.monotonic()
    resp = client.post("/api/projects/demo/doctor", json={"timeout": 1})
    elapsed = time.monotonic() - started
    assert resp.status_code == 200 and elapsed < 1.35
    check = next(row for row in resp.json()["checks"] if row["layer"] == "research")
    assert check["probe_status"] == "timed_out" and check["connectivity"] == "timed_out"

    answers = [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:4860:4860::8888", 443, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
    ]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: answers)

    def probe_dual_stack(argv, repo, output, timeout):
        if argv[:2] == [sys.executable, "-c"]:
            harness = """
import socket
def deny_lookup(*args, **kwargs):
    raise AssertionError("unexpected DNS lookup")
def connect(sock, address):
    if sock.family == socket.AF_INET6:
        raise OSError("network unreachable")
    assert sock.family == socket.AF_INET and address == ("8.8.8.8", 443)
socket.getaddrinfo = deny_lookup
socket.socket.connect = connect
"""
            subprocess.run([*argv[:2], harness + argv[2], *argv[3:]], check=True, text=True, capture_output=True, timeout=5)
            return {"status": "succeeded"}
        return {"status": "failed"}

    monkeypatch.setattr(processes, "run", probe_dual_stack)
    dual = client.post("/api/projects/demo/doctor", json={"timeout": 5})
    assert dual.status_code == 200
    dual_check = next(row for row in dual.json()["checks"] if row["layer"] == "research")
    assert dual_check["connectivity"] == "tcp_reachable"
