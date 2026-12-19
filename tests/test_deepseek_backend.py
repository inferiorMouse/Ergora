"""A completed SDK turn must not silently bypass restricted call acceptance."""

import json
import os
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

import ergora.agents.attempts.invocation as agents
import ergora.agents.backend_adapters.registry as agent_backends
from ergora.data.drivers import deepseek
from ergora.definitions import agents as agent_definitions
from ergora.evidence.mcp_cleanup import SEARCH_AUTH_ENV
from ergora.runtime.process import processes


def test_deepseek_probe_disables_bytecode(tmp_path):
    (_, command), = agent_backends.for_binding(binding()).probe_commands(tmp_path)
    assert command[1:3] == ["-I", "-B"] and command[-1] == "--check"


def binding():
    return {"tool": "deepseek-harness", "python": sys.executable, "model": "fixture-model",
            "base_url": "http://127.0.0.1:1/v1", "api_key_env": "FIXTURE_MODEL_KEY"}


@pytest.mark.skipif(sys.platform != "linux", reason="Read-only SDK adapter currently admits Linux/WSL2")
@pytest.mark.parametrize("case", ["complete", "unfinished", "tool-error", "fenced-json", "wrong-schema",
                                  "zero-usage", "absent-usage", "invalid-usage"])
def test_native_completion_and_result_are_independent_acceptance_checks(tmp_path, monkeypatch, case):
    expected = {"summary": "Supplied evidence reviewed", "artifacts": {"response": "Coverage"}, "decision": "approve"}
    sdk_tokens = {"inputTokens": 30, "outputTokens": 11, "totalTokens": 48, "cacheReadTokens": 7}
    assistant = {"type": "assistant/message", "data": {"usage": sdk_tokens}}
    native = {"session_id": "fixed-session", "finish_reason": "completed", "events": [assistant],
              "final_response": json.dumps(expected)}
    if case == "unfinished":
        native["finish_reason"] = "max_tokens"
    elif case == "tool-error":
        native["events"].append({"type": "tool/result", "data": {"message": {"isError": True}}})
    elif case == "fenced-json":
        native["final_response"] = "```json\n" + native["final_response"] + "\n```"
    elif case == "wrong-schema":
        native["final_response"] = json.dumps({**expected, "decision": "accept"})
    elif case == "zero-usage":
        assistant["data"]["usage"] = {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}
    elif case == "absent-usage":
        assistant["data"].clear()
    elif case == "invalid-usage":
        assistant["data"]["usage"] = {**sdk_tokens, "totalTokens": True}

    def run(argv, cwd, output, timeout, stdin, env, **kwargs):
        assert argv[:3] == [sys.executable, "-I", "-B"]
        request_path = Path(argv[4])
        request = json.loads(request_path.read_text(encoding="utf-8"))
        assert request["binding"] == binding() and request["mode"] == "text-only" and request["task_mcp"] is None
        assert request["prompt"] == "Review supplied material" and request["schema"] == agent_definitions.result_schema(["response"], True)
        (request_path.parent / "native-result.json").write_text(json.dumps(native), encoding="utf-8")
        output.mkdir()
        # Even a valid stdout cannot mask a failed native receipt.
        (output / "stdout.txt").write_text(json.dumps(expected), encoding="utf-8")
        return {"status": "succeeded", "returncode": 0, "output": str(output)}

    monkeypatch.setattr(processes, "run", run)
    result = agents.invoke(binding(), "reviewer", "Review supplied material", tmp_path, tmp_path / "output", 12,
                           agent_definitions.result_schema(["response"], True), mode="text-only")
    if case in ("complete", "zero-usage", "absent-usage", "invalid-usage"):
        assert result["status"] == "succeeded" and json.loads(Path(result["result"]).read_text()) == expected
    else:
        assert result["status"] == "failed" and "Invalid structured agent result" in result["error"]
        assert not (tmp_path / "output/result.json").exists()
    usage = result["native_usage"]
    source = tmp_path / "output.protocol/native-result.json"
    if case == "invalid-usage":
        assert usage["available"] is False and usage["state"] == "invalid"
    elif case == "unfinished":
        assert usage == {"available": False, "state": "incomplete",
                         "source_sha256": sha256(source.read_bytes()).hexdigest()}
    else:
        assert usage["source_sha256"] == sha256(source.read_bytes()).hexdigest() and usage["event_index"] == 0
        if case in ("zero-usage", "absent-usage"):
            assert usage["available"] is False and "sdk_tokens" not in usage
            assert usage["state"] == ("zero_or_unreported" if case == "zero-usage" else "unreported")
        else:
            assert usage["available"] is True and usage["sdk_tokens"] == sdk_tokens


@pytest.mark.skipif(sys.platform != "linux", reason="Read-only SDK adapter currently admits Linux/WSL2")
@pytest.mark.parametrize("mode", ["native", "workspace-task-mcp"])
def test_unadmitted_modes_fail_before_creating_protocol_or_running_model(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(processes, "run", lambda *args, **kwargs: pytest.fail("Unsupported call reached process owner"))
    with pytest.raises(ValueError, match="does not support"):
        agents.invoke(binding(), "reviewer", "Review", tmp_path, tmp_path / "output", 12, mode=mode)
    assert list(tmp_path.iterdir()) == []


@pytest.fixture
def native_archive(tmp_path):
    protocol = tmp_path / "run.protocol"
    cwd = tmp_path / "run.cwd"
    home = protocol / "native-home"
    archive = home / "sessions/project/fixed-session/session.v4.jsonl"
    archive.parent.mkdir(parents=True)
    identity = protocol / "native-identity.json"
    identity.write_text(json.dumps({"session_id": "fixed-session", "home": str(home), "profile": "sdk-minimal"}))
    header = {"version": 4, "id": "fixed-session", "cwd": str(cwd)}
    raw = (json.dumps(header) + "\n" + json.dumps({"type": "text", "text": "历史🙂" * 9001}, ensure_ascii=False) + "\n").encode()
    archive.write_bytes(raw)
    adapter = agent_backends.for_binding(binding())
    return adapter, protocol, cwd, identity, archive, raw


@pytest.mark.skipif(sys.platform != "linux", reason="Native archive reads admit Linux/WSL2")
@pytest.mark.parametrize("limit", [4093, 65536])
def test_archived_history_reconstructs_multibyte_bytes_without_starting_backend(native_archive, monkeypatch, limit):
    adapter, protocol, cwd, _, archive, original = native_archive
    monkeypatch.setattr(processes, "run", lambda *args, **kwargs: pytest.fail("Archive read started a process"))
    monkeypatch.setattr(adapter, "executable", lambda: pytest.fail("Archive read inspected the interpreter"))
    offset, revision, reconstructed = 0, None, bytearray()
    while True:
        page = adapter.archived_history(protocol, cwd=cwd, offset=offset, limit=limit, revision=revision)
        chunk = page["content"].encode()
        assert page["available"] and 0 < len(chunk) == page["bytes_read"] <= limit
        assert page["offset"] == offset and page["size_bytes"] == len(original)
        assert not page["complete"] and page["writer_state"] == "unconfirmed"
        assert revision is None or page["revision"] == revision
        reconstructed.extend(chunk)
        if page["next_offset"] is None:
            break
        revision, offset = page["revision"], page["next_offset"]
        assert offset == len(reconstructed)
    assert reconstructed == original == archive.read_bytes()


@pytest.mark.skipif(sys.platform != "linux", reason="Native archive reads admit Linux/WSL2")
@pytest.mark.parametrize("change", ["append", "replace"])
def test_archived_history_rejects_old_revision_after_file_changes(native_archive, change):
    adapter, protocol, cwd, _, archive, original = native_archive
    first = adapter.archived_history(protocol, cwd=cwd, offset=0, limit=4093, revision=None)
    if change == "append":
        with archive.open("ab") as stream:
            stream.write(b'{"type":"session/end-seed"}\n')
    else:
        replacement = archive.with_suffix(".replacement")
        replacement.write_bytes(original)
        replacement.replace(archive)
    with pytest.raises(ValueError, match="changed; restart"):
        adapter.archived_history(protocol, cwd=cwd, offset=first["next_offset"], limit=4093, revision=first["revision"])
    fresh = adapter.archived_history(protocol, cwd=cwd, offset=0, limit=4093, revision=None)
    assert fresh["revision"] != first["revision"]


@pytest.mark.skipif(sys.platform != "linux", reason="Native archive reads admit Linux/WSL2")
@pytest.mark.parametrize("change", ["home", "session", "cwd", "generation", "symlink", "fifo"])
def test_archived_history_refuses_unrelated_or_unsupported_storage(native_archive, change):
    import os

    adapter, protocol, cwd, identity, archive, original = native_archive
    if change in ("home", "session"):
        document = json.loads(identity.read_bytes())
        document["home" if change == "home" else "session_id"] = "other"
        identity.write_text(json.dumps(document))
    elif change == "cwd":
        archive.write_bytes(original.replace(str(cwd).encode(), str(cwd.with_name("other.cwd")).encode(), 1))
    elif change == "generation":
        archive.with_name("session.v4.1.jsonl").write_bytes(b"future generation\n")
    else:
        archive.unlink()
        if change == "symlink":
            outside = protocol.parent / "unrelated.txt"
            outside.write_bytes(original)
            archive.symlink_to(outside)
        else:
            os.mkfifo(archive)
    with pytest.raises((OSError, ValueError)):
        adapter.archived_history(protocol, cwd=cwd, offset=0, limit=4093, revision=None)


@pytest.mark.skipif(sys.platform != "linux", reason="Native archive reads admit Linux/WSL2")
def test_archived_history_refuses_intermediate_ancestor_symlink(native_archive, tmp_path):
    adapter, protocol, cwd, _, _, _ = native_archive
    real = tmp_path / "real" / "runs"
    real.mkdir(parents=True)
    protocol.rename(real / protocol.name)
    alias = tmp_path / "alias"
    alias.symlink_to(real.parent, target_is_directory=True)
    protocol = alias / "runs" / protocol.name
    identity = protocol / "native-identity.json"
    document = json.loads(identity.read_bytes())
    document["home"] = str(protocol / "native-home")
    identity.write_text(json.dumps(document))
    with pytest.raises(OSError):
        adapter.archived_history(protocol, cwd=cwd, offset=0, limit=4093, revision=None)


@pytest.mark.skipif(sys.platform != "linux", reason="Native archive reads admit Linux/WSL2")
@pytest.mark.parametrize("addition", ["generation", "session"])
def test_archived_history_refuses_layout_changes_during_a_page(native_archive, monkeypatch, addition):
    adapter, protocol, cwd, _, archive, _ = native_archive
    original_decoder = deepseek.codecs.getincrementaldecoder

    def mutate_after_listing(encoding):
        if addition == "generation":
            archive.with_name("session.v4.1.jsonl").write_bytes(b"future generation\n")
        else:
            (archive.parent.parent / "another-session").mkdir()
        return original_decoder(encoding)

    monkeypatch.setattr(deepseek.codecs, "getincrementaldecoder", mutate_after_listing)
    with pytest.raises(ValueError, match="directory changed"):
        adapter.archived_history(protocol, cwd=cwd, offset=0, limit=4093, revision=None)


@pytest.mark.parametrize('tools', [[], ["list", "read"], ["list", "read", "web_search"]])
def test_current_sdk_driver_runs_one_new_input_and_retains_mcp_and_notification_records(tmp_path, tools):
    protocol = tmp_path / 'protocol'
    protocol.mkdir()
    cwd = tmp_path / 'repo'
    cwd.mkdir()
    expected = {'summary': 'one current input', 'artifacts': {'response': 'observed'}}
    request = {'binding': binding(), 'prompt': 'Read the selected evidence', 'cwd': str(cwd),
               'schema': agent_definitions.result_schema(['response']), 'mode': 'task-mcp' if tools else 'text-only',
               'task_tools': tools,
               'task_mcp': {'command': sys.executable, 'args': ['-I', '-B', '-m', 'ergora.agents.mcp.server', 'scope', 'digest', 'audit']}
                           if tools else None}
    source = protocol / 'request.json'
    source.write_text(json.dumps(request))
    code = r'''
import json,os,sys
from pathlib import Path
from types import SimpleNamespace
from dataclasses import dataclass
from ergora.data.drivers import deepseek
from ergora.evidence.mcp_cleanup import SEARCH_AUTH_ENV
request = json.loads(Path(sys.argv[1]).read_text())
expected = json.loads(sys.argv[2])
@dataclass
class Notice:
    method: str
    payload: dict
class Harness:
    def __init__(self, **options):
        self.options = options
        assert options['cwd'] == request['cwd'] == options['runtime_cwd']
        assert Path(options['dsh_home']).is_dir()
        patch = json.loads(Path(options['patches'][0]).read_text())
        disabled = {item['id'] for item in patch if item.get('disabled')}
        assert {'persistent-bash', 'persistent-pwsh', 'tool-fs', 'tool-working-directory', 'mcp-resources'}.issubset(disabled)
        plugins = [item['insert'][0] for item in patch if 'insert' in item]
        assert plugins[0]['config']['providers']['ergora']['retryPolicy']['maxRetries'] == 0
        assert ('mcp-ergora-task' in [item['id'] for item in plugins]) == (request['task_mcp'] is not None)
        if request['task_mcp'] is not None:
            assert plugins[-1]['config']['args'] == request['task_mcp']['args']
        assert os.environ['FIXTURE_MODEL_KEY'] == 'no-real-model'
        assert os.environ.get(SEARCH_AUTH_ENV) == ('per-attempt' if 'web_search' in request['task_tools'] else None)
        assert 'FIXTURE_UNRELATED_CREDENTIAL' not in os.environ
    def __enter__(self):
        print('fixture SDK diagnostic')
        return self
    def __exit__(self, *args):
        pass
    def run(self, prompt, *, session_id, on_notification):
        assert prompt.startswith(request['prompt']) and 'JSON object matching this schema' in prompt
        on_notification(Notice('session.status', {'sessionId': session_id, 'status': 'idle'}))
        return SimpleNamespace(session_id=session_id, finish_reason='completed', final_response=json.dumps(expected), events=[])
sys.modules['deepseek_harness'] = SimpleNamespace(DeepSeekHarness=Harness)
deepseek.installed_versions = lambda: {'deepseek-harness-sdk':'0.2.2rc2','deepseek-harness-runtime-bin':'0.2.2rc2'}
sys.argv = ['driver',sys.argv[1]]
deepseek.main()
'''
    result = subprocess.run([sys.executable, '-c', code, str(source), json.dumps(expected)],
                            env={**os.environ, 'FIXTURE_MODEL_KEY': 'no-real-model', 'FIXTURE_UNRELATED_CREDENTIAL': 'not-forwarded',
                                 SEARCH_AUTH_ENV: 'per-attempt'},
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == expected and 'fixture SDK diagnostic' in result.stderr
    native = json.loads((protocol / 'native-result.json').read_text())
    identity = json.loads((protocol / 'native-identity.json').read_text())
    assert native['finish_reason'] == 'completed' and native['session_id'] == identity['session_id']
    assert json.loads(native['final_response']) == expected
    assert json.loads((protocol / 'native-events.jsonl').read_text())['method'] == 'session.status'


@pytest.mark.parametrize(
    "bad_url,expected_pattern",
    [
        ("", r"reviewer binding at /base_url"),
        (" https://api.example.com/v1", r"whitespace or control characters"),
        ("https://api.example.com/v1 ", r"whitespace or control characters"),
        ("https://api.example.com/a b", r"whitespace or control characters"),
        ("https://api.example.com/v1\t", r"whitespace or control characters"),
        ("https://api.example.com/v1\r\nX-Hdr: 1", r"whitespace or control characters"),
        ("https://api.example.com/v1\u00a0", r"whitespace or control characters"),
        ("https://api.example.com/v1\u2028", r"whitespace or control characters"),
        ("https://api.example.com/v1\x00", r"reviewer binding at /base_url"),
        ("https://api.example.com/v1\x01", r"whitespace or control characters"),
        ("https://api.example.com/v1\x1f", r"whitespace or control characters"),
        ("https://api.example.com/v1\x7f", r"whitespace or control characters"),
        ("https://api.example.com/v1\x80", r"whitespace or control characters"),
        ("https://api.example.com/v1\x85", r"whitespace or control characters"),
        ("https://api.example.com/v1\x9f", r"whitespace or control characters"),
        ("https://@api.example.com/v1", r"embedded credentials"),
        ("https://:@api.example.com/v1", r"embedded credentials"),
        ("https://user:@api.example.com/v1", r"embedded credentials"),
        ("https://:pass@api.example.com/v1", r"embedded credentials"),
        ("https://api.example.com:99999/v1", r"Invalid port"),
        ("https://api.example.com:abc/v1", r"Invalid port"),
        ("https://api.example.com:0/v1", r"Invalid port"),
        ("https://api.example.com:/v1", r"Invalid port"),
        ("https://api.example.com|other/v1", r"invalid hostname"),
        ("https://api.example.com/v1?", r"query or fragment"),
        ("https://api.example.com/v1#", r"query or fragment"),
        ("ftp://api.example.com/v1", r"absolute HTTP"),
        ("https://api.example.com/v1?k=v", r"query or fragment"),
        ("https://api.example.com/v1#frag", r"query or fragment"),
    ],
)
def test_deepseek_validate_binding_rejects_malformed_base_url(bad_url, expected_pattern):
    adapter = agent_backends.for_binding({**binding(), "base_url": bad_url})
    with pytest.raises(ValueError, match=expected_pattern):
        adapter.validate_binding("reviewer")


def test_deepseek_binding_rejects_credentials_before_schema_diagnostics():
    adapter = agent_backends.for_binding({**binding(), "base_url": "https://fixture-user:fixture-secret@api.example.com/\x00"})
    with pytest.raises(ValueError, match="whitespace or control characters") as refusal:
        adapter.validate_binding("reviewer")
    assert "fixture-user" not in str(refusal.value) and "fixture-secret" not in str(refusal.value)
    assert refusal.value.__cause__ is None


@pytest.mark.parametrize(
    "valid_url",
    [
        "https://api.example.com/v1",
        "https://api.example.com:8443/v1",
        "http://127.0.0.1:8080/v1",
        "http://api.example.com/v1",
    ],
)
def test_deepseek_validate_binding_accepts_clean_http_and_https_base_urls(valid_url):
    adapter = agent_backends.for_binding({**binding(), "base_url": valid_url})
    adapter.validate_binding("reviewer")
