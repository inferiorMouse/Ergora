"""Shared native agent-session test fixtures."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

import ergora.agents.runs as agent_runs
import ergora.configuration.projects as projects
from ergora.storage.state import State


def create_agent_project(tmp_path: Path) -> tuple[State, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    state = State(tmp_path / "data")
    projects.create(state, "demo", repo)
    return state, repo


def make_native_session_case(tmp_path: Path, monkeypatch):
    if sys.platform != "linux":
        pytest.skip("Persistent native sessions require the Linux/WSL2 process owner")
    state, repo = create_agent_project(tmp_path)
    programs = tmp_path / "session-bin"
    programs.mkdir()
    script = programs / "codex"
    script.write_text(
        f"#!{sys.executable}\n"
        + r"""
import json, os, pathlib, subprocess, sys, time, uuid
args = sys.argv[1:]
if args == ['--version']:
    print('codex-cli 0.167.1-fixture')
    raise SystemExit(0)
prompt = sys.stdin.read()
home = pathlib.Path(os.environ['CODEX_HOME'])
saved = home / 'thread.json'
if 'resume' in args:
    native = json.loads(saved.read_text())
    assert args[args.index('resume') + 1] == native['id']
else:
    assert not saved.exists()
    native = {'id': str(uuid.uuid4()), 'turns': 0, 'nonce': 'fixture-original'}
native['turns'] += 1
saved.write_text(json.dumps(native))
repo = pathlib.Path.cwd()
with (repo / 'native-calls.jsonl').open('a') as stream:
    stream.write(json.dumps({'argv': args, 'home': str(home), 'id': native['id'], 'prompt': prompt}) + '\n')
print(json.dumps({'type': 'thread.started', 'thread_id': native['id']}), flush=True)
if prompt.startswith('SLEEP'):
    code = 'import time;time.sleep(40)'
    child = subprocess.Popen([sys.executable, '-c', code], start_new_session=True)
    (repo / 'escape-pid').write_text(str(child.pid))
    (repo / 'native-ready').touch()
    time.sleep(40)
if prompt.startswith('PAUSE'):
    time.sleep(.4)
(repo / ('turn-' + str(native['turns']) + '.txt')).write_text(prompt)
result_path = pathlib.Path(args[args.index('--output-last-message') + 1])
if '--output-schema' in args:
    schema = json.loads(pathlib.Path(args[args.index('--output-schema') + 1]).read_text())
    result = {'summary': native['nonce'], 'artifacts': {k: 'fixture evidence' for k in schema['properties']['artifacts']['required']}}
    if 'decision' in schema['required']:
        result['decision'] = 'approve'
    result_path.write_text(json.dumps(result))
else:
    result_path.write_text(native['nonce'] + ' turn ' + str(native['turns']))
print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1, 'output_tokens': 1}}), flush=True)
""",
        encoding="utf-8",
    )
    script.chmod(0o700)
    monkeypatch.setenv("PATH", str(programs) + os.pathsep + os.environ["PATH"])
    selected = {"tool": "codex", "model": "gpt-6.3-astra", "reasoning_effort": "xhigh"}
    projects.bind(state, "demo", "implementer", selected, state.project("demo")["revision"])
    config = tmp_path / "session.toml"
    config.write_text('model = "gpt-6.3-astra"\nmodel_reasoning_effort = "xhigh"\n', encoding="utf-8")
    return state, repo, config, agent_runs
