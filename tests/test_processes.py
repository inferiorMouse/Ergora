import ast
import hashlib
import json
import os
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from ergora.runtime import processes
from ergora.storage.state import file_lock


@pytest.mark.skipif(sys.platform != 'linux', reason='PID-bound Linux local notification')
@pytest.mark.parametrize('wrappers', ['python', 'libc'])
def test_notification_binds_the_original_identity_before_signalling(monkeypatch, wrappers):
    import signal

    if wrappers == 'libc':
        monkeypatch.delattr(os, 'pidfd_open', raising=False)
        monkeypatch.delattr(signal, 'pidfd_send_signal', raising=False)
    child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(30)'], start_new_session=True)
    try:
        expected = processes.identity(child.pid)
        with pytest.raises(ValueError, match='identity changed'):
            processes.notify_identity({**expected, 'start_ticks': str(int(expected['start_ticks']) + 1)}, signal.SIGTERM)
        assert child.poll() is None
        processes.notify_identity(expected, signal.SIGTERM)
        assert child.wait(timeout=5) == -signal.SIGTERM
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()


@pytest.mark.skipif(sys.platform != 'linux', reason='Dedicated supervised Linux process owner')
def test_slow_supervised_reader_receives_complete_large_utf8_input(tmp_path):
    reader = 'import sys,time,hashlib;time.sleep(.35);print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())'
    controller = (
        'import sys,time,json;from pathlib import Path;from ergora.runtime import processes;'
        "payload='漢字\\r\\nline\\n'*32768;started=time.monotonic();"
        f'result=processes.run([sys.executable,"-c",{reader!r}],Path({str(tmp_path)!r}),'
        f'Path({str(tmp_path / "output")!r}),5,payload,supervised=True,'
        'stop_requested=lambda:time.monotonic()-started>=5);print(json.dumps(result))'
    )
    result = subprocess.run([sys.executable, '-c', controller], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['status'] == 'succeeded'
    expected = hashlib.sha256(('漢字\r\nline\n' * 32768).encode()).hexdigest()
    assert (tmp_path / 'output/stdout.txt').read_text().strip() == expected


def test_unicode_paths_and_stdin_are_literal_utf8(tmp_path):
    cwd = tmp_path / '项目 with spaces'
    cwd.mkdir()
    script = cwd / '处理.py'
    script.write_text('import json,sys;print(json.dumps([sys.argv[1:],sys.stdin.read()],ensure_ascii=False))', encoding='utf-8')
    literal = '中文 & $HOME %PATH% !quoted! "value"'
    result = processes.run([sys.executable, str(script), literal], cwd, tmp_path / 'output', 10, literal)
    assert result['status'] == 'succeeded'
    assert json.loads((tmp_path / 'output/stdout.txt').read_text(encoding='utf-8')) == [[literal], literal]


def test_powershell_utf8_bom_inputs_roundtrip(tmp_path, capsys):
    import ergora.configuration.projects as projects
    import ergora.definitions.skills as skill_assets
    import ergora.interfaces.cli as cli
    from ergora.storage.state import State

    repo = tmp_path / '项目'
    subprocess.run(['git', 'init', str(repo)], check=True, capture_output=True)
    state = State(tmp_path / 'data')
    projects.create(state, 'demo', repo)
    binding = tmp_path / 'binding.json'
    binding.write_text(json.dumps({'tool': 'command', 'argv': [sys.executable, '-c',
                       'import sys;print(sys.stdin.read())']}), encoding='utf-8-sig')
    prompt = tmp_path / 'prompt.md'
    prompt.write_text('中文提示', encoding='utf-8-sig')
    prefix = ['--home', str(state.root)]
    assert cli.main([*prefix, 'project', 'bind', 'demo', 'reviewer', '--binding', str(binding), '--revision', '1']) == 0
    capsys.readouterr()
    assert cli.main([*prefix, 'run', 'agent', 'run', 'demo', 'reviewer', '--prompt', str(prompt)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert Path(result['output'], 'stdin.txt').read_text(encoding='utf-8') == '中文提示'
    bundle = tmp_path / 'bom-skill'
    bundle.mkdir()
    (bundle / 'SKILL.md').write_text('---\nname: bom-skill\ndescription: 中文技能\n---\n中文操作\n', encoding='utf-8-sig')
    imported = skill_assets.import_bundle(state, 'demo', bundle)
    assert skill_assets.get(state, 'demo', imported['digest'])['name'] == 'bom-skill'


@pytest.mark.parametrize('finish', ['normal', 'timeout', 'deadline', 'stop-request'])
def test_command_completion_stops_descendants(tmp_path, finish):
    ready, late = tmp_path / 'ready', tmp_path / 'late'
    child = f'import time;from pathlib import Path;Path({str(ready)!r}).touch();time.sleep(4);Path({str(late)!r}).touch()'
    code = (
        'import subprocess,sys,time;from pathlib import Path;'
        f'subprocess.Popen([sys.executable,"-c",{child!r}]);\n'
        f'while not Path({str(ready)!r}).exists():time.sleep(.01)\n'
        + ('time.sleep(20)' if finish != 'normal' else '')
    )
    result = processes.run(
        [sys.executable, '-c', code], tmp_path, tmp_path / 'output', 2 if finish == 'timeout' else 10,
        deadline=time.monotonic() + 2 if finish == 'deadline' else None,
        stop_requested=ready.exists if finish == 'stop-request' else None,
    )
    assert ready.exists(), 'The real descendant must start before completion/timeout'
    assert result['status'] == {'normal': 'succeeded', 'stop-request': 'cancelled'}.get(finish, 'timed_out')
    time.sleep(4.2)
    assert not late.exists()


@pytest.mark.parametrize('activity', ['stdout', 'stderr', 'quiet', 'deadline'])
def test_inactivity_window_tracks_progress_without_renewing_budget(tmp_path, activity):
    interval = .6
    process = 'import time, sys; '
    if activity == 'quiet':
        process += 'time.sleep(3)'
    else:
        stream = 'stderr' if activity == 'stderr' else 'stdout'
        process += f'[ (print(i, file=sys.{stream}, flush=True), time.sleep(.08)) for i in range(12)]'
    deadline = time.monotonic() + .75 if activity == 'deadline' else None
    result = processes.run([sys.executable, '-c', process], tmp_path, tmp_path / 'output', None,
                           inactivity_timeout=interval, deadline=deadline)
    if activity in ('quiet', 'deadline'):
        assert result['status'] == 'timed_out'
        assert result.get('timeout_reason') == ('inactivity' if activity == 'quiet' else None)
    else:
        assert result['status'] == 'succeeded'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX Popen/wait owner')
@pytest.mark.parametrize('delay', ['activity-sample', 'child-wait'])
def test_watchdog_cannot_accept_completion_past_the_absolute_deadline(tmp_path, monkeypatch, delay):
    clock = [10.0]
    monkeypatch.setattr(processes, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    sample = processes._InactivityClock.remaining
    waits = []

    def remaining(activity):
        if delay == 'activity-sample':
            clock[0] = 11.0
        return sample(activity)

    class Process:
        pid = 123
        returncode = 0

        def __init__(self, *args, **kwargs):
            pass

        def wait(self, timeout=None):
            waits.append(timeout)
            if timeout is not None:
                clock[0] = 11.0
            return self.returncode

    monkeypatch.setattr(processes._InactivityClock, 'remaining', remaining)
    monkeypatch.setattr(processes.subprocess, 'Popen', Process)
    monkeypatch.setattr(processes.os, 'killpg', lambda *args: None)
    result = processes.run(['fixture'], tmp_path, tmp_path / 'output', 10, deadline=11, inactivity_timeout=2)
    assert result['status'] == 'timed_out' and 'timeout_reason' not in result
    assert waits == ([None] if delay == 'activity-sample' else [.2, None])


@pytest.mark.parametrize('setup_seconds', [.5, 1])
def test_absolute_deadline_covers_setup_and_post_spawn_wait(tmp_path, monkeypatch, setup_seconds):
    clock = [10.0]
    monkeypatch.setattr(processes, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    write = Path.write_text

    def write_input(path, *args, **kwargs):
        result = write(path, *args, **kwargs)
        if path.name == 'stdin.txt':
            clock[0] += setup_seconds
        return result

    monkeypatch.setattr(Path, 'write_text', write_input)
    waits, killed = [], []

    class Process:
        pid = 123
        returncode = 0

        def __init__(self, *args, **kwargs):
            assert clock[0] < 11, 'Expired command must never reach Popen'
            clock[0] += .25

        def wait(self, timeout=None):
            waits.append(timeout)
            return self.returncode

    monkeypatch.setattr(processes.subprocess, 'Popen', Process)
    monkeypatch.setattr(processes.os, 'killpg', lambda *args: killed.append(args), raising=False)
    if os.name == 'nt':
        pytest.skip('POSIX Popen/wait owner; the Windows command gate is tested separately')
    result = processes.run(['fixture'], tmp_path, tmp_path / 'output', 10, deadline=11)
    assert result['status'] == ('succeeded' if setup_seconds < 1 else 'timed_out')
    assert result['returncode'] == (0 if setup_seconds < 1 else None)
    assert waits == ([.25, None] if setup_seconds < 1 else [])
    if setup_seconds < 1:
        assert killed[0] == (123, processes.signal.SIGTERM) and killed[-1] == (123, processes.signal.SIGKILL)
    else:
        assert killed == []


@pytest.mark.skipif(os.name == 'nt', reason='Validate the POSIX prelaunch deadline')
@pytest.mark.parametrize('cancelled', [False, True])
def test_posix_deadline_is_checked_after_stop_callback(tmp_path, monkeypatch, cancelled):
    clock = [10.0]
    monkeypatch.setattr(processes, 'time', SimpleNamespace(monotonic=lambda: clock[0]))

    def stop_requested():
        clock[0] = 11.0
        return cancelled

    monkeypatch.setattr(processes.subprocess, 'Popen', lambda *a, **kw: pytest.fail('No child is due'))
    result = processes.run(['fixture'], tmp_path, tmp_path / 'output', 10, deadline=11, stop_requested=stop_requested)
    assert result['status'] == ('cancelled' if cancelled else 'timed_out')
    assert result['returncode'] is None


@pytest.mark.parametrize('delays,returncode,expected', [
    ((0, .1, 0), 0, 'succeeded'),
    ((1, 0, 0), 0, 'timed_out'),
    ((0, 1, 0), 0, 'timed_out'),
    ((0, .1, .5), 41, 'timed_out'),
    ((0, .1, 0), 41, 'failed'),
    ((0, 0, 0), 0, 'cancelled'),
    ((1, 0, 0), 0, 'cancelled'),
])
@pytest.mark.parametrize('inactivity_timeout', [None, 2])
def test_windows_deadline_is_not_renewed_at_the_command_gate(
        tmp_path, monkeypatch, delays, returncode, expected, inactivity_timeout):
    setup_seconds, assignment_seconds, completion_seconds = delays
    stop_after_setup = expected == 'cancelled'
    clock = [10.0]
    monkeypatch.setattr(processes, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    released, closed = [], []

    class Job:
        def __enter__(self):
            clock[0] += setup_seconds
            return self

        def __exit__(self, *args):
            closed.append(True)

        def assign(self, pid):
            clock[0] += assignment_seconds

    class Process:
        pid = 123

        def __init__(self):
            assert clock[0] < 10.5, 'Expired gate must never reach Popen'
            assert not stop_after_setup, 'Stopped gate must never reach Popen'
            self.returncode = returncode

        def communicate(self, payload=None, timeout=None):
            if payload is not None:
                released.append((json.loads(payload), timeout))
                clock[0] += completion_seconds
            else:
                assert closed, 'The original job must close before final pipe collection'

    monkeypatch.setitem(sys.modules, 'ergora.runtime.windows_job', SimpleNamespace(Job=Job))
    monkeypatch.setattr(processes.subprocess, 'Popen', lambda *args, **kwargs: Process())
    monkeypatch.setattr(processes.subprocess, 'CREATE_NEW_PROCESS_GROUP', 512, raising=False)
    output = tmp_path / 'output'
    output.mkdir()
    result = processes._run_windows(['fixture'], tmp_path, output, 10, 'input', None, deadline=10.5,
                                    stop_requested=lambda: stop_after_setup, inactivity_timeout=inactivity_timeout)
    assert result['status'] == expected
    assert len(released) == (1 if not stop_after_setup and setup_seconds + assignment_seconds < .5 else 0)
    if released:
        assert released[0][0] == {'argv': ['fixture'], 'stdin': 'input', 'deadline_monotonic': 10.5}
        assert 0 < released[0][1] <= .2
    assert closed == [True]


def test_windows_stop_during_wait_keeps_cancellation_at_the_deadline(tmp_path, monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(processes, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    job = SimpleNamespace(assign=lambda pid: None)
    monkeypatch.setitem(sys.modules, 'ergora.runtime.windows_job', SimpleNamespace(Job=lambda: nullcontext(job)))

    def communicate(payload=None, timeout=None):
        if payload is not None:
            clock[0] = 11.0
            assert timeout is not None
            raise subprocess.TimeoutExpired('fixture', timeout)

    child = SimpleNamespace(pid=1, returncode=1, communicate=communicate)
    monkeypatch.setattr(processes.subprocess, 'Popen', lambda *args, **kwargs: child)
    output = tmp_path / 'output'
    output.mkdir()
    result = processes._run_windows(['fixture'], tmp_path, output, 10, '', None, deadline=11.0,
                                    stop_requested=lambda: clock[0] == 11.0)
    assert result['status'] == 'cancelled'


@pytest.mark.parametrize('read_seconds,encode_seconds,deadline,admitted', [
    (.1, .1, 10.5, True), (.6, 0, 10.5, False), (0, .6, 10.5, False), (.6, .6, None, True)])
def test_windows_child_admission_checks_after_complete_input_preparation(read_seconds, encode_seconds, deadline, admitted):
    # Execute the exact entry branch on this host, without claiming native Windows.
    entry = ast.parse(Path(processes.__file__).read_text(encoding='utf-8')).body[-1]
    clock, launches = [10.0], []

    class Input(str):
        def encode(self, encoding):
            clock[0] += encode_seconds
            return super().encode(encoding)

    def read_request(stream):
        clock[0] += read_seconds
        return {'argv': ['fixture'], 'stdin': Input('input\r\n漢字'), 'deadline_monotonic': deadline}

    def launch(argv, **kwargs):
        launches.append((clock[0], argv, kwargs['input']))
        return SimpleNamespace(returncode=0)

    namespace = {'__name__': '__main__', 'os': SimpleNamespace(name='nt'),
                 'sys': SimpleNamespace(argv=['processes.py', '--windows-child'], stdin=None),
                 'json': SimpleNamespace(load=read_request), 'subprocess': SimpleNamespace(run=launch),
                 'time': SimpleNamespace(monotonic=lambda: clock[0])}
    with pytest.raises(SystemExit):
        exec(compile(ast.Module(body=[entry], type_ignores=[]), processes.__file__, 'exec'), namespace)  # noqa: S102
    assert len(launches) == int(admitted)
    if launches:
        actual_time, argv, payload = launches[0]
        assert deadline is None or actual_time < deadline
        assert argv == ['fixture'] and payload == 'input\r\n漢字'.encode()


def test_cross_process_file_lock_exclusion_and_recovery(tmp_path):
    path = tmp_path / 'run.lock'
    script = ('from pathlib import Path;import sys;from ergora.storage.state import file_lock;'
              'lock=file_lock(Path(sys.argv[1]),blocking=False);lock.__enter__();print("acquired")')
    with file_lock(path):
        result = subprocess.run([sys.executable, '-c', script, str(path)], capture_output=True, text=True, timeout=10)
        assert result.returncode != 0 and 'BlockingIOError' in result.stderr
    result = subprocess.run([sys.executable, '-c', script, str(path)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0 and 'acquired' in result.stdout


@pytest.mark.skipif(os.name != 'nt', reason='Windows Job Object controller-death contract')
def test_controller_death_kills_job_before_delayed_write(tmp_path):
    ready, late = tmp_path / 'ready', tmp_path / 'late'
    target = f'import time;from pathlib import Path;Path({str(ready)!r}).touch();time.sleep(3);Path({str(late)!r}).touch()'
    controller = ('from pathlib import Path;import sys;from ergora.runtime import processes;'
                  f'processes.run([sys.executable,"-c",{target!r}],Path({str(tmp_path)!r}),Path({str(tmp_path / "output")!r}),20)')
    process = subprocess.Popen([sys.executable, '-c', controller], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(.02)
        assert ready.exists()
        process.kill()
        process.communicate(timeout=10)
        time.sleep(3.2)
        assert not late.exists()
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=10)


@pytest.mark.skipif(os.name != 'nt', reason='Windows console cancellation contract')
def test_native_console_event_cancels_and_stops_descendants(tmp_path):
    fixture = Path(__file__).parent / 'fixtures/windows_cancel.py'
    result = subprocess.run([sys.executable, str(fixture), str(tmp_path)],
                            creationflags=vars(subprocess)['CREATE_NEW_CONSOLE'],
                            capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'cancellation and descendant cleanup: PASS' in result.stdout


@pytest.mark.skipif(os.name != 'nt', reason='Windows job assignment gate')
def test_job_assignment_failure_never_launches_command(tmp_path, monkeypatch):
    from ergora.runtime.windows_job import Job

    def refuse(self, pid):
        raise OSError('fixture assignment denied')

    monkeypatch.setattr(Job, 'assign', refuse)
    marker = tmp_path / 'unexpected'
    with pytest.raises(OSError, match='assignment denied'):
        processes.run([sys.executable, '-c', f'from pathlib import Path;Path({str(marker)!r}).touch()'],
                      tmp_path, tmp_path / 'output', 10)
    assert not marker.exists()


@pytest.mark.skipif(os.name != 'nt', reason='Native Windows command selection')
def test_windows_batch_launcher_is_explicitly_rejected(tmp_path):
    script = tmp_path / 'not-native.cmd'
    script.write_text('@echo unexpected', encoding='ascii')
    with pytest.raises(ValueError, match='batch launchers'):
        processes.run([str(script)], tmp_path, tmp_path / 'output', 10)


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux PID recycling guard')
def test_reaped_leader_with_recycled_pid_is_not_signalled(tmp_path, monkeypatch):
    stamps = iter([
        {'pid': 4242, 'start_ticks': '100', 'boot_id': 'boot-a'},
        {'pid': 4242, 'start_ticks': '200', 'boot_id': 'boot-a'},
    ])
    killed = []

    class Process:
        pid = 4242
        returncode = None

        def __init__(self, *args, **kwargs):
            pass

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

    monkeypatch.setattr(processes.subprocess, 'Popen', Process)
    monkeypatch.setattr(processes, '_process_stamp', lambda pid: next(stamps))
    monkeypatch.setattr(processes.os, 'killpg', lambda *args: killed.append(args))
    result = processes.run(['fixture'], tmp_path, tmp_path / 'output', 10)
    assert result['status'] == 'succeeded'
    assert killed == []


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux supervised cleanup isolation')
def test_supervised_reap_runs_even_if_stdio_close_raises(tmp_path, monkeypatch):
    reaped = []

    class BrokenStream:
        def close(self):
            raise BrokenPipeError('pipe closed')

    class Process:
        pid = 5151
        returncode = 0
        stdin = BrokenStream()
        stdout = BrokenStream()

        def __init__(self, *args, **kwargs):
            pass

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(processes, '_adopt_children', lambda: None)
    monkeypatch.setattr(processes.subprocess, 'Popen', Process)
    monkeypatch.setattr(processes, '_reap_children', lambda: reaped.append('reaped') or [])
    result = processes.run(
        ['fixture'], tmp_path, tmp_path / 'output', 10,
        supervised=True, stdio_exchange=lambda proc, out: None,
    )
    assert result['status'] == 'succeeded'
    assert reaped == ['reaped']


@pytest.mark.skipif(os.name == 'nt', reason='POSIX O_NOFOLLOW lock check')
def test_file_lock_refuses_symlink_and_honors_timeout(tmp_path):
    target = tmp_path / 'real.txt'
    target.write_text('keep', encoding='utf-8')
    link = tmp_path / 'bad.lock'
    link.symlink_to(target)
    with pytest.raises(OSError), file_lock(link):
        pass
    lock_path = tmp_path / 'timed.lock'
    script = ('from pathlib import Path;import sys,time;from ergora.storage.state import file_lock;'
              'lock=file_lock(Path(sys.argv[1]),blocking=True,timeout=0.1);lock.__enter__()')
    with file_lock(lock_path):
        result = subprocess.run([sys.executable, '-c', script, str(lock_path)], capture_output=True, text=True, timeout=10)
        assert result.returncode != 0 and 'BlockingIOError' in result.stderr


def test_record_cleanup_writes_atomically_and_cleans_pending_temp_on_conflict(tmp_path):
    processes._record_cleanup(tmp_path, {'status': 'clean', 'reaped': []})
    target = tmp_path / 'process-cleanup.json'
    assert json.loads(target.read_text(encoding='utf-8')) == {'status': 'clean', 'reaped': []}
    if os.name != 'nt':
        assert (target.stat().st_mode & 0o777) == 0o600
    assert list(tmp_path.glob('.pending-cleanup-*')) == []
    with pytest.raises(FileExistsError):
        processes._record_cleanup(tmp_path, {'status': 'duplicate'})
    assert json.loads(target.read_text(encoding='utf-8')) == {'status': 'clean', 'reaped': []}
    assert list(tmp_path.glob('.pending-cleanup-*')) == []


@pytest.mark.skipif(sys.platform != "linux", reason="Process supervision requires Linux")
@pytest.mark.parametrize("boundary", ["creation", "cleanup"])
def test_first_sigterm_cannot_interrupt_supervised_cleanup(tmp_path, boundary):
    fixture = Path(__file__).parent / "fixtures/signal_windows.py"
    result = subprocess.run([sys.executable, str(fixture), str(tmp_path), boundary],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads(result.stdout)
    assert summary["status"] == "cancelled"
    assert summary["late_write"] is False
