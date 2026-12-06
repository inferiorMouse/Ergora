import ctypes
import errno
import json
import os
import shutil
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

import ergora.agents.check_operations as development_native
import ergora.agents.invocation as agents
import ergora.agents.runs as agent_runs
import ergora.autopilot._events as autopilot_events
import ergora.configuration.projects as projects
import ergora.improvement.evaluation as evaluation
import ergora.improvement.kernel as kernel
import ergora.operations.tools as tools
import ergora.storage.assets as assets
from ergora.autopilot import _store
from ergora.storage.state import State

_WINDOWS_BINARY = 0x8000
_NATIVE_WINDOWS = pytest.mark.skipif(os.name != 'nt', reason='Native Windows contracts')


@pytest.fixture
def windows_file_api(monkeypatch):
    api = Mock()
    api.CreateFileW.return_value = 101
    api.GetFileInformationByHandleEx.return_value = 1
    api.CloseHandle.return_value = 1
    convert = Mock()
    crt = ModuleType('msvcrt')
    monkeypatch.setattr(crt, 'open_osfhandle', convert, raising=False)
    monkeypatch.setitem(sys.modules, 'msvcrt', crt)
    monkeypatch.setattr(ctypes, 'WinDLL', Mock(return_value=api), raising=False)
    monkeypatch.setattr(ctypes, 'get_last_error', lambda: 5, raising=False)
    monkeypatch.setattr(ctypes, 'WinError', lambda code: OSError(code, 'Simulated Windows API failure'), raising=False)
    monkeypatch.setattr(os, 'O_BINARY', _WINDOWS_BINARY, raising=False)
    platform = SimpleNamespace(platform='win32')
    monkeypatch.setattr(assets, 'sys', platform)
    return api, convert


def test_autopilot_event_journal_uses_binary_descriptors(tmp_path, monkeypatch):
    state = State(tmp_path)
    run_id = '0123456789abcdef'
    run_dir = state.root / 'autopilot' / 'runs' / run_id
    run_dir.mkdir(parents=True)
    _store.save_run_state(run_dir, {"kind": "autopilot-run", "schema_version": 1, "run_id": run_id})
    journal = run_dir / 'events.jsonl'
    original = b'{"seq":4,"event":"original"}\r\n'
    journal.write_bytes(original)
    real_flag = getattr(os, 'O_BINARY', 0)
    binary_flag = real_flag or 0x8000
    opens: list[int] = []

    def observe_open(path, flags, *args):
        opens.append(flags)
        return os.open(path, flags if real_flag else flags & ~binary_flag, *args)

    simulated_os = SimpleNamespace(**{**vars(os), 'O_BINARY': binary_flag, 'open': observe_open})
    monkeypatch.setattr(autopilot_events, 'os', simulated_os)

    created = autopilot_events.append_event(run_dir, 'appended', {})
    observed = autopilot_events.read_run_events(run_dir)['events']

    assert created['seq'] == 5
    assert [entry['seq'] for entry in observed] == [4, 5]
    assert len(opens) == 3 and all(flags & binary_flag for flags in opens)
    raw = journal.read_bytes()
    assert raw.startswith(original)
    assert raw[len(original):].endswith(b'}\n')


def test_autopilot_event_tail_closes_descriptor_when_stream_setup_fails(tmp_path, monkeypatch):
    (tmp_path / 'events.jsonl').write_bytes(b'{"seq":1,"event":"started"}\n')
    opened: list[int] = []

    def fail_fdopen(fd, *_args, **_kwargs):
        opened.append(fd)
        raise OSError(errno.EMFILE, 'Could not create event stream')

    simulated_os = SimpleNamespace(**{**vars(os), 'fdopen': fail_fdopen})
    monkeypatch.setattr(autopilot_events, 'os', simulated_os)

    try:
        assert autopilot_events.read_recent_events(tmp_path, 1) == []
        fd, = opened
        with pytest.raises(OSError) as error:
            os.fstat(fd)
        assert error.value.errno == errno.EBADF
    finally:
        for fd in opened:
            with suppress(OSError):
                os.close(fd)


def test_windows_nofollow_rejects_nul_before_native_path_conversion(tmp_path, windows_file_api):
    api, convert = windows_file_api
    path = tmp_path / 'prefix.json\0suffix'
    with pytest.raises(ValueError, match='embedded null'):
        assets.open_windows_nofollow_fd(path, share_write=True)
    api.CreateFileW.assert_not_called()
    convert.assert_not_called()


def test_windows_round_publication_releases_directory_handle_for_cleanup(tmp_path, windows_file_api):
    api, convert = windows_file_api
    folder = tmp_path / 'rounds'
    folder.mkdir()

    def directory_attributes(_handle, _kind, out, _size):
        ctypes.cast(out, ctypes.POINTER(ctypes.c_uint32))[0] = 0x10
        return 1

    api.GetFileInformationByHandleEx.side_effect = directory_attributes
    convert.return_value = os.open(os.devnull, os.O_RDONLY)
    with assets.pinned_directory(folder) as descriptor:
        assert descriptor is None
        os.fstat(convert.return_value)
        assets.write_atomic_bytes(folder / 'round.json', b'{}', exclusive=True)
    # Pin the directory with FILE_TRAVERSE | FILE_READ_ATTRIBUTES and FILE_SHARE_READ | FILE_SHARE_WRITE (no FILE_SHARE_DELETE).
    api.CreateFileW.assert_called_once_with(str(folder.absolute()), 0xA0, 3, None, 3, 0x02200000, None)
    with pytest.raises(OSError):
        os.fstat(convert.return_value)
    shutil.rmtree(folder)


def test_windows_round_publication_rejects_a_regular_file(tmp_path, windows_file_api):
    api, convert = windows_file_api
    path = tmp_path / 'rounds'
    path.touch()
    with pytest.raises(ValueError, match='Expected a directory: rounds'), assets.pinned_directory(path):
        pytest.fail('Regular file admitted as a publication directory')
    api.CloseHandle.assert_called_once_with(101)
    convert.assert_not_called()


@pytest.mark.parametrize('failure', ['reparse', 'attributes', 'crt'])
def test_windows_control_input_rejects_unsafe_handle_and_closes_it(tmp_path, windows_file_api, failure):
    api, convert = windows_file_api
    path = tmp_path / 'ordinary-name.json'
    path.write_bytes(b'original bytes')
    if failure == 'reparse':
        def reparse_attributes(_handle, _kind, out, _size):
            ctypes.cast(out, ctypes.POINTER(ctypes.c_uint32))[0] = 0x400
            return 1

        api.GetFileInformationByHandleEx.side_effect = reparse_attributes
        expected_error = ValueError
    else:
        expected_error = OSError
        if failure == 'attributes':
            api.GetFileInformationByHandleEx.return_value = 0
        else:
            convert.side_effect = OSError('Simulated CRT conversion failure')
    with pytest.raises(expected_error):
        assets.read_regular_bytes(path, max_bytes=128)
    api.CreateFileW.assert_called_once_with(str(path), 0x80000000, 3, None, 3, 0x00200000, None)
    api.CloseHandle.assert_called_once_with(101)
    if failure == 'crt':
        convert.assert_called_once_with(101, os.O_RDONLY | _WINDOWS_BINARY)
    else:
        convert.assert_not_called()


@pytest.mark.parametrize('contract,share_mode', [(False, 3), (True, 1)])
@pytest.mark.parametrize('limit', [3, 4])
def test_windows_bounded_read_transfers_handle_to_crt(tmp_path, monkeypatch, windows_file_api, contract, share_mode, limit):
    api, convert = windows_file_api
    path = tmp_path.resolve() / 'read.json'
    raw = b'a\r\nb'
    path.write_bytes(raw)
    opened = []

    def open_file(_handle, _flags):
        fd = os.open(path, os.O_RDONLY | os.O_BINARY) if os.name == 'nt' else os.open(path, os.O_RDONLY)
        opened.append(fd)
        return fd

    convert.side_effect = open_file

    def read():
        if contract:
            return assets.read_windows_contract(path, limit)
        return assets.read_regular_bytes(path, max_bytes=limit)

    if limit < len(raw):
        with pytest.raises(ValueError, match='size limit|byte limit'):
            read()
    else:
        assert read() == raw
    api.CreateFileW.assert_called_once_with(str(path), 0x80000000, share_mode, None, 3, 0x00200000, None)
    convert.assert_called_once_with(101, os.O_RDONLY | _WINDOWS_BINARY)
    api.CloseHandle.assert_not_called()
    with pytest.raises(OSError):
        os.fstat(opened[0])


@pytest.mark.skipif(os.name != 'posix', reason='POSIX fixture simulates a Windows ancestor replacement')
def test_windows_strict_read_rechecks_ancestor_after_open_before_read(tmp_path, monkeypatch, windows_file_api):
    api, convert = windows_file_api
    original = tmp_path.resolve() / 'original'
    original.mkdir()
    moved = original.with_name('moved')
    path = original / 'evidence.json'
    path.write_bytes(b'original bytes')
    descriptors = []

    def replace_ancestor(*_args):
        original.rename(moved)
        original.symlink_to(moved, target_is_directory=True)
        return 101

    def convert_original(*_args):
        descriptor = os.open(moved / path.name, os.O_RDONLY)
        descriptors.append(descriptor)
        return descriptor

    def forbid_read(*_args, **_kwargs):
        pytest.fail('Read attempted before the strict ancestor recheck')

    api.CreateFileW.side_effect = replace_ancestor
    convert.side_effect = convert_original
    monkeypatch.setattr(os, 'fdopen', forbid_read)
    with pytest.raises(ValueError, match='symlinks or reparse points'):
        assets.read_regular_bytes(path, max_bytes=128, reject_symlink_ancestors=True)
    api.CreateFileW.assert_called_once()
    api.CloseHandle.assert_not_called()
    with pytest.raises(OSError):
        os.fstat(descriptors[0])


def _win_permission_error(code: int, message: str) -> PermissionError:
    if os.name == 'nt':
        return PermissionError(errno.EACCES, message, None, code)

    class _SimulatedWinPermissionError(PermissionError):
        pass

    err = _SimulatedWinPermissionError(errno.EACCES, message)
    err.winerror = code  # type: ignore[attr-defined]
    return err


def test_windows_write_atomic_bytes_retries_transient_sharing_violations(tmp_path, monkeypatch):
    target = tmp_path / 'marker.json'
    target.write_bytes(b'old')
    sleeps: list[float] = []
    replace_calls = 0
    real_replace = os.replace

    def flaky_replace(src, dst):
        nonlocal replace_calls
        replace_calls += 1
        if replace_calls < 3:
            raise _win_permission_error(32, 'Sharing violation')
        return real_replace(src, dst)

    def fatal_replace(src, dst):
        raise _win_permission_error(19, 'Write protected')

    simulated_os = SimpleNamespace(**{**vars(os), 'name': 'nt', 'replace': flaky_replace})
    monkeypatch.setattr(assets, 'os', simulated_os)
    monkeypatch.setattr(assets.time, 'sleep', sleeps.append)

    assets.write_atomic_bytes(target, b'new')
    assert target.read_bytes() == b'new'
    assert replace_calls == 3 and len(sleeps) == 2

    simulated_os.replace = fatal_replace
    with pytest.raises(PermissionError, match='Write protected'):
        assets.write_atomic_bytes(target, b'blocked')
    assert len(sleeps) == 2 and not list(tmp_path.glob('.pending-*'))

    exclusive_target = tmp_path / 'exclusive.json'
    renames: list[tuple[str, Path]] = []
    real_rename = os.rename

    def exclusive_rename(src, dst):
        renames.append((src, dst))
        if Path(dst).exists():
            raise FileExistsError(dst)
        return real_rename(src, dst)

    simulated_os.rename = exclusive_rename
    assets.write_atomic_bytes(exclusive_target, b'once', exclusive=True)
    assert exclusive_target.read_bytes() == b'once' and len(renames) == 1
    with pytest.raises(FileExistsError):
        assets.write_atomic_bytes(exclusive_target, b'twice', exclusive=True)
    assert exclusive_target.read_bytes() == b'once' and not list(tmp_path.glob('.pending-*'))


@_NATIVE_WINDOWS
def test_windows_default_data_and_explicit_home(tmp_path, monkeypatch):
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    monkeypatch.delenv('ERGORA_HOME', raising=False)
    assert State().root == tmp_path / 'Ergora/data'
    monkeypatch.setenv('ERGORA_HOME', str(tmp_path / 'custom'))
    assert State().root == tmp_path / 'custom'


@_NATIVE_WINDOWS
def test_linux_only_tools_and_reference_fail_with_wsl_guidance(tmp_path):
    repo = tmp_path / 'repo'
    subprocess.run(['git', 'init', str(repo)], check=True, capture_output=True)
    state = State(tmp_path / 'data')
    projects.create(state, 'demo', repo)
    projects.bind(state, 'demo', 'implementer', {'tool': 'mini-swe-agent', 'python': sys.executable, 'model': 'provider/model'}, 1)
    projects.bind(state, 'demo', 'kernel', {'tool': 'forgekernel', 'python': sys.executable, 'checkout': str(repo), 'task': str(repo)}, 2)
    checks = {item['layer']: item for item in tools.doctor(state, 'demo')['checks']}
    assert not checks['implementer']['installed'] and 'WSL2' in checks['implementer']['platform_note']
    assert not checks['kernel']['installed'] and 'WSL2' in checks['kernel']['reason']
    run = agent_runs.run_agent(state, 'demo', 'implementer', 'fixture')
    assert run['status'] == 'failed' and 'WSL2' in run['error']
    with pytest.raises(ValueError, match='WSL2'):
        kernel.create(state, 'demo')
    with pytest.raises(ValueError, match='WSL2'):
        development_native.task_fixed_candidate_check({}, state.root, "status-fixed-check", {})
    assert not kernel.listing(state, 'demo')


@_NATIVE_WINDOWS
def test_legacy_codepage_does_not_change_unicode_memory_and_skill_files(tmp_path):
    root = tmp_path / '中文 profile'
    root.mkdir()
    repo = root / 'repo'
    subprocess.run(['git', 'init', str(repo)], check=True, capture_output=True)
    script = '''import json,sys
from pathlib import Path
import ergora.configuration.projects as projects
import ergora.improvement.memory as memory
import ergora.definitions.skills as skill_assets
import ergora.operations.tools as tools
import ergora.agents.runs as agent_runs
from ergora.autopilot import _store
from ergora.storage.state import State
root=Path(sys.argv[1]);state=State(root/'data')
projects.create(state,'demo',root/'repo')
memory.save(state,'demo','中文长期记忆',{'uri':'manual:中文','revision':'v1'})
bundle=root/'test-skill';bundle.mkdir()
(bundle/'SKILL.md').write_text('---\\nname: test-skill\\ndescription: 中文技能\\n---\\n中文操作说明\\n',encoding='utf-8')
item=skill_assets.import_bundle(state,'demo',bundle)
projects.bind(state,'demo','reviewer',{'tool':'command','argv':[sys.executable,'-c','import sys;print(sys.stdin.read())']},1)
run=agent_runs.run_agent(state,'demo','reviewer','中文提示',skill_names=['test-skill'])
assert run['status']=='succeeded',run
assert '中文操作说明' in Path(run['output'],'stdout.txt').read_text(encoding='utf-8')
assert memory.search(state,'demo','中文')['results'][0]['text']=='中文长期记忆'
print(json.dumps({'digest':skill_assets.get(state,'demo',item['digest'])['digest']}))
'''
    env = dict(os.environ, PYTHONUTF8='0', PYTHONIOENCODING='utf-8')
    result = subprocess.run([sys.executable, '-c', script, str(root)], env=env, capture_output=True,
                            text=True, encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(json.loads(result.stdout)['digest']) == 64


@_NATIVE_WINDOWS
def test_container_override_cannot_disable_native_windows_sandbox(tmp_path):
    with pytest.raises(ValueError, match='native Codex sandbox'):
        agents.invoke({'tool': 'codex', 'sandbox': 'current-container'}, 'implementer', 'fixture',
                      tmp_path, tmp_path / 'output', 5)


@_NATIVE_WINDOWS
def test_windows_evaluator_uses_project_relative_native_executable(tmp_path):
    repo = tmp_path / 'repo'
    subprocess.run(['git', 'init', str(repo)], check=True, capture_output=True)
    program = repo / 'tools/scorer.exe'
    program.parent.mkdir()
    shutil.copyfile(sys.executable, program)
    state = State(tmp_path / 'data')
    projects.create(state, 'demo', repo)
    manifest = {'schema_version': 1, 'evaluator_argv': ['.\\tools\\scorer'], 'evaluator_files': [],
                'timeout_seconds': 5, 'minimum_gain': 0.1, 'max_reported_cost': 1,
                'cases': [{'id': split, 'split': split, 'input': split}
                          for split in ('train', 'validation', 'holdout')]}
    registered = evaluation.register(state, 'demo', manifest)
    assert Path(registered['manifest']['evaluator_argv'][0]) == program
    batch = repo / 'tools/scorer.cmd'
    batch.write_text('@echo unexpected', encoding='ascii')
    with pytest.raises(ValueError, match='batch launchers'):
        evaluation.register(state, 'demo', {**manifest, 'evaluator_argv': [str(batch)]})
