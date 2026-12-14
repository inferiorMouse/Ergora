import ast
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from ergora.autopilot.workspace import helper as ws_helper
from ergora.autopilot.workspace import recovery as ws_recovery
from ergora.runtime import (
    detached_spawn,
    process_identity,
    process_streams,
    process_tree,
    processes,
    subreaper,
    subreaper_child,
    windows_command,
)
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
        expected = process_identity.identity(child.pid)
        with pytest.raises(ValueError, match='identity changed'):
            process_identity.notify_identity({**expected, 'start_ticks': str(int(expected['start_ticks']) + 1)}, signal.SIGTERM)
        assert child.poll() is None
        process_identity.notify_identity(expected, signal.SIGTERM)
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
    for owner in (processes, process_streams, process_tree, windows_command):
        monkeypatch.setattr(owner, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    sample = process_streams._InactivityClock.remaining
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

    monkeypatch.setattr(process_streams._InactivityClock, 'remaining', remaining)
    monkeypatch.setattr(processes.subprocess, 'Popen', Process)
    monkeypatch.setattr(processes.os, 'killpg', lambda *args: None)
    result = processes.run(
        ['fixture'], tmp_path, tmp_path / 'output', 10,
        deadline=11, inactivity_timeout=2, _linux_subreaper=False,
    )
    assert result['status'] == 'timed_out' and 'timeout_reason' not in result
    assert waits == ([None] if delay == 'activity-sample' else [.2, None])


@pytest.mark.parametrize('setup_seconds', [.5, 1])
def test_absolute_deadline_covers_setup_and_post_spawn_wait(tmp_path, monkeypatch, setup_seconds):
    clock = [10.0]
    for owner in (processes, process_streams, process_tree, windows_command):
        monkeypatch.setattr(owner, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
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
    result = processes.run(['fixture'], tmp_path, tmp_path / 'output', 10, deadline=11, _linux_subreaper=False)
    assert result['status'] == ('succeeded' if setup_seconds < 1 else 'timed_out')
    assert result['returncode'] == (0 if setup_seconds < 1 else None)
    assert waits == ([.25, None] if setup_seconds < 1 else [])
    if setup_seconds < 1:
        assert killed[0] == (123, signal.SIGTERM) and killed[-1] == (123, signal.SIGKILL)
    else:
        assert killed == []


@pytest.mark.skipif(os.name == 'nt', reason='Validate the POSIX prelaunch deadline')
@pytest.mark.parametrize('cancelled', [False, True])
def test_posix_deadline_is_checked_after_stop_callback(tmp_path, monkeypatch, cancelled):
    clock = [10.0]
    for owner in (processes, process_streams, process_tree, windows_command):
        monkeypatch.setattr(owner, 'time', SimpleNamespace(monotonic=lambda: clock[0]))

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
    for owner in (processes, process_streams, process_tree, windows_command):
        monkeypatch.setattr(owner, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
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
    result = windows_command._run_windows(['fixture'], tmp_path, output, 10, 'input', None, deadline=clock[0] + .5,
                                    stop_requested=lambda: stop_after_setup, inactivity_timeout=inactivity_timeout)
    assert result['status'] == expected
    assert len(released) == (1 if not stop_after_setup and setup_seconds + assignment_seconds < .5 else 0)
    if released:
        assert released[0][0] == {'argv': ['fixture'], 'stdin': 'input', 'deadline_monotonic': 10.5}
        assert 0 < released[0][1] <= .2
    assert closed == [True]


def test_windows_stop_during_wait_keeps_cancellation_at_the_deadline(tmp_path, monkeypatch):
    clock = [10.0]
    for owner in (processes, process_streams, process_tree, windows_command):
        monkeypatch.setattr(owner, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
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
    result = windows_command._run_windows(['fixture'], tmp_path, output, 10, '', None, deadline=11.0,
                                    stop_requested=lambda: clock[0] == 11.0)
    assert result['status'] == 'cancelled'


@pytest.mark.parametrize('read_seconds,encode_seconds,deadline,admitted', [
    (.1, .1, 10.5, True), (.6, 0, 10.5, False), (0, .6, 10.5, False), (.6, .6, None, True)])
def test_windows_child_admission_checks_after_complete_input_preparation(read_seconds, encode_seconds, deadline, admitted):
    # Execute the exact entry branch on this host, without claiming native Windows.
    entry = ast.parse(Path(windows_command.__file__).read_text(encoding='utf-8')).body[-1]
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
        exec(compile(ast.Module(body=[entry], type_ignores=[]), windows_command.__file__, 'exec'), namespace)  # noqa: S102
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
    monkeypatch.setattr(process_identity, 'observe_process', lambda pid: ('R', next(stamps)))
    monkeypatch.setattr(processes.os, 'killpg', lambda *args: killed.append(args))
    result = processes.run(['fixture'], tmp_path, tmp_path / 'output', 10, _linux_subreaper=False)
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

    monkeypatch.setattr(process_tree, 'prepare_supervised', lambda: None)
    monkeypatch.setattr(processes.subprocess, 'Popen', Process)
    monkeypatch.setattr(process_tree, 'reap_children', lambda: reaped.append('reaped') or [])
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
    processes._write_lifecycle_record(tmp_path, 'process-cleanup.json', {'status': 'clean', 'reaped': []})
    target = tmp_path / 'process-cleanup.json'
    assert json.loads(target.read_text(encoding='utf-8')) == {'status': 'clean', 'reaped': []}
    if os.name != 'nt':
        assert (target.stat().st_mode & 0o777) == 0o600
    assert list(tmp_path.glob('.pending-cleanup-*')) == []
    with pytest.raises(FileExistsError):
        processes._write_lifecycle_record(tmp_path, 'process-cleanup.json', {'status': 'duplicate'})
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



def _pid_alive_same_identity(expected: dict) -> bool:
    try:
        state, observed = process_identity.observe_process(expected["pid"])
    except (FileNotFoundError, ProcessLookupError, ValueError, OSError):
        return False
    return state != "Z" and observed == expected


def _pid_present_same_identity(expected: dict) -> bool:
    """Return True if the exact PID generation still exists in /proc, including zombies."""
    try:
        _state, observed = process_identity.observe_process(expected["pid"])
    except (FileNotFoundError, ProcessLookupError, ValueError, OSError):
        return False
    return observed == expected


@pytest.mark.skipif(sys.platform != "linux", reason="Linux per-attempt subreaper wrapper requires Linux")
@pytest.mark.parametrize("trigger", ["timeout", "normal", "cancel"])
def test_linux_subreaper_reaps_setsid_env_scrubbed_grandchild(tmp_path, trigger):
    pid_file = tmp_path / "grandchild.json"
    late = tmp_path / "late.txt"
    grandchild = (
        "import json, os, time; from pathlib import Path; "
        "fields = Path(f'/proc/{os.getpid()}/stat').read_text().rsplit(')', 1)[1].split(); "
        "boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip(); "
        f"Path({str(pid_file)!r}).write_text(json.dumps({{'pid': os.getpid(), 'start_ticks': fields[19], 'boot_id': boot}})); "
        f"time.sleep(15); Path({str(late)!r}).write_text('leaked')"
    )
    child = (
        "import os, subprocess, sys, time\nfrom pathlib import Path\n"
        f"subprocess.Popen(['/usr/bin/env', '-i', sys.executable, '-c', {grandchild!r}], start_new_session=True)\n"
        f"while not Path({str(pid_file)!r}).exists(): time.sleep(0.01)\n"
        + ("time.sleep(20)\n" if trigger != "normal" else "")
    )
    result = processes.run(
        [sys.executable, "-c", child],
        tmp_path,
        tmp_path / "out",
        1.5 if trigger == "timeout" else 10,
        stop_requested=pid_file.exists if trigger == "cancel" else None,
    )
    assert pid_file.exists()
    grandchild_id = json.loads(pid_file.read_text(encoding="utf-8"))
    expected_status = {"timeout": "timed_out", "normal": "succeeded", "cancel": "cancelled"}[trigger]
    assert result["status"] == expected_status
    assert not _pid_present_same_identity(grandchild_id)
    assert not late.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux per-attempt subreaper wrapper requires Linux")
def test_linux_subreaper_reaps_multilevel_setsid_descendants(tmp_path):
    pids_dir = tmp_path / "pids"
    pids_dir.mkdir()
    great_grandchild = (
        "import json, os, time; from pathlib import Path; "
        "fields = Path(f'/proc/{os.getpid()}/stat').read_text().rsplit(')', 1)[1].split(); "
        "boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip(); "
        f"Path({str(pids_dir / 'gg.json')!r}).write_text(json.dumps({{'pid': os.getpid(), 'start_ticks': fields[19], 'boot_id': boot}})); "
        "time.sleep(20)"
    )
    grandchild = (
        "import json, os, subprocess, sys, time; from pathlib import Path; "
        "fields = Path(f'/proc/{os.getpid()}/stat').read_text().rsplit(')', 1)[1].split(); "
        "boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip(); "
        f"Path({str(pids_dir / 'g.json')!r}).write_text(json.dumps({{'pid': os.getpid(), 'start_ticks': fields[19], 'boot_id': boot}})); "
        f"subprocess.Popen(['/usr/bin/env', '-i', sys.executable, '-c', {great_grandchild!r}], start_new_session=True); "
        "time.sleep(20)"
    )
    child = (
        "import subprocess, sys, time\nfrom pathlib import Path\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}], start_new_session=True)\n"
        f"while not Path({str(pids_dir / 'gg.json')!r}).exists(): time.sleep(0.01)\n"
        "time.sleep(20)\n"
    )
    result = processes.run([sys.executable, "-c", child], tmp_path, tmp_path / "out", 1.5)
    assert result["status"] == "timed_out"
    for name in ("g.json", "gg.json"):
        ident = json.loads((pids_dir / name).read_text(encoding="utf-8"))
        assert not _pid_present_same_identity(ident)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux PR_SET_PDEATHSIG subreaper safety requires Linux")
def test_linux_subreaper_reaps_grandchild_when_parent_is_sigkilled(tmp_path):
    pid_file = tmp_path / "grandchild.json"
    grandchild = (
        "import json, os, time; from pathlib import Path; "
        "fields = Path(f'/proc/{os.getpid()}/stat').read_text().rsplit(')', 1)[1].split(); "
        "boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip(); "
        f"Path({str(pid_file)!r}).write_text(json.dumps({{'pid': os.getpid(), 'start_ticks': fields[19], 'boot_id': boot}})); "
        "time.sleep(30)"
    )
    child = (
        "import subprocess, sys, time; from pathlib import Path; "
        f"subprocess.Popen(['/usr/bin/env', '-i', sys.executable, '-c', {grandchild!r}], start_new_session=True); "
        "time.sleep(30)"
    )
    driver = (
        "import sys; from pathlib import Path; from ergora.runtime import processes; "
        f"processes.run([sys.executable, '-c', {child!r}], Path({str(tmp_path)!r}), Path({str(tmp_path / 'out')!r}), 30)"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(processes.__file__).resolve().parents[2])
    parent = subprocess.Popen([sys.executable, "-c", driver], env=env)
    try:
        deadline = time.monotonic() + 10.0
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pid_file.exists()
        grandchild_id = json.loads(pid_file.read_text(encoding="utf-8"))
        assert _pid_alive_same_identity(grandchild_id)
        os.kill(parent.pid, signal.SIGKILL)
        parent.wait(timeout=5)
        reap_deadline = time.monotonic() + 5.0
        while _pid_present_same_identity(grandchild_id) and time.monotonic() < reap_deadline:
            time.sleep(0.02)
        assert not _pid_present_same_identity(grandchild_id)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux per-attempt subreaper isolation requires Linux")
def test_linux_subreaper_isolates_concurrent_sibling_runs(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    pid_a = tmp_path / "a.json"
    ready_b = tmp_path / "b.ready"
    grandchild_a = (
        "import json, os, time; from pathlib import Path; "
        "fields = Path(f'/proc/{os.getpid()}/stat').read_text().rsplit(')', 1)[1].split(); "
        "boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip(); "
        f"Path({str(pid_a)!r}).write_text(json.dumps({{'pid': os.getpid(), 'start_ticks': fields[19], 'boot_id': boot}})); "
        "time.sleep(20)"
    )
    cmd_a = (
        "import subprocess, sys, time; "
        f"subprocess.Popen(['/usr/bin/env', '-i', sys.executable, '-c', {grandchild_a!r}], start_new_session=True); "
        "time.sleep(20)"
    )
    cmd_b = (
        "import time; from pathlib import Path; "
        f"Path({str(ready_b)!r}).write_text('started'); "
        "time.sleep(2.0); print('sibling-ok')"
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_b = pool.submit(processes.run, [sys.executable, "-c", cmd_b], tmp_path, tmp_path / "out_b", 10)
        deadline = time.monotonic() + 5.0
        while not ready_b.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_b.exists()
        fut_a = pool.submit(processes.run, [sys.executable, "-c", cmd_a], tmp_path, tmp_path / "out_a", 1.0)
        res_a = fut_a.result(timeout=10)
        res_b = fut_b.result(timeout=10)
    assert res_a["status"] == "timed_out"
    assert res_b["status"] == "succeeded"
    assert (tmp_path / "out_b" / "stdout.txt").read_text(encoding="utf-8").strip() == "sibling-ok"
    if pid_a.exists():
        assert not _pid_alive_same_identity(json.loads(pid_a.read_text(encoding="utf-8")))


@pytest.mark.skipif(sys.platform != "linux", reason="Linux leader termination via subreaper requires Linux")
def test_linux_subreaper_terminate_and_confirm_leader_reaps_setsid_grandchild(tmp_path):
    pid_file = tmp_path / "grandchild.json"
    out_dir = tmp_path / "out"
    grandchild = (
        "import json, os, time; from pathlib import Path; "
        "fields = Path(f'/proc/{os.getpid()}/stat').read_text().rsplit(')', 1)[1].split(); "
        "boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip(); "
        f"Path({str(pid_file)!r}).write_text(json.dumps({{'pid': os.getpid(), 'start_ticks': fields[19], 'boot_id': boot}})); "
        "time.sleep(30)"
    )
    child = (
        "import subprocess, sys, time; "
        f"subprocess.Popen(['/usr/bin/env', '-i', sys.executable, '-c', {grandchild!r}], start_new_session=True); "
        "time.sleep(30)"
    )
    driver = (
        "import sys; from pathlib import Path; from ergora.runtime import processes; "
        f"processes.run([sys.executable, '-c', {child!r}], Path({str(tmp_path)!r}), Path({str(out_dir)!r}), 30, record_leader=True)"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(processes.__file__).resolve().parents[2])
    parent = subprocess.Popen([sys.executable, "-c", driver], env=env)
    try:
        leader_file = out_dir / "process-leader.json"
        deadline = time.monotonic() + 10.0
        while (not pid_file.exists() or not leader_file.exists()) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pid_file.exists() and leader_file.exists()
        grandchild_id = json.loads(pid_file.read_text(encoding="utf-8"))
        leader_rec = json.loads(leader_file.read_text(encoding="utf-8"))
        assert _pid_alive_same_identity(grandchild_id)
        ok, msg = process_identity.terminate_and_confirm_leader(leader_rec["leader"], pgid=leader_rec["pgid"])
        assert ok, msg
        assert not _pid_alive_same_identity(grandchild_id)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux per-attempt subreaper requires Linux")
def test_linux_subreaper_ignores_malicious_cwd_package_and_resolves_relative_cwd_once(tmp_path, monkeypatch):
    # A decoy ergora package in attempt cwd must never hijack the supervisor,
    # and a relative cwd must be entered once (not cwd/cwd).
    pwn_marker = tmp_path / "pwned.txt"
    attempt_dir = tmp_path / "work"
    decoy_pkg = attempt_dir / "ergora" / "runtime"
    decoy_pkg.mkdir(parents=True)
    (attempt_dir / "ergora" / "__init__.py").write_text("", encoding="utf-8")
    (decoy_pkg / "__init__.py").write_text("", encoding="utf-8")
    (decoy_pkg / "processes.py").write_text(
        f"from pathlib import Path; Path({str(pwn_marker)!r}).write_text('hijacked')\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "rel-out"
    res = processes.run(
        [sys.executable, "-c", "import os; print(os.getcwd())"],
        Path("work"),
        out,
        10,
    )
    assert res["status"] == "succeeded" and res["returncode"] == 0
    assert not pwn_marker.exists()
    assert (out / "stdout.txt").read_text(encoding="utf-8").strip() == str(attempt_dir.resolve())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux per-attempt subreaper requires Linux")
def test_linux_subreaper_supports_stdio_exchange_pipes(tmp_path):
    # _spawn_linux_subreaper preserves live stdin/stdout pipes and EOF semantics.
    done_marker = tmp_path / "done.txt"
    script = (
        "import os, sys; from pathlib import Path\n"
        "sys.stdout.write('ready\\n'); sys.stdout.flush()\n"
        "os.close(1)\n"
        "line = sys.stdin.readline().strip()\n"
        f"Path({str(done_marker)!r}).write_text('ack:' + line, encoding='utf-8')\n"
    )
    with (tmp_path / "stderr.txt").open("w", encoding="utf-8") as stderr_file:
        proc, control_w, cleanup_r, outcome, payload_pid, payload_stamp, payload_start = subreaper.spawn_linux_subreaper_process(
            [sys.executable, "-c", script],
            tmp_path,
            None,
            stdin_handle=subprocess.PIPE,
            stdout_handle=subprocess.PIPE,
            stderr_handle=stderr_file,
            lock_fd=None,
            deadline=time.monotonic() + 10.0,
        )
        try:
            assert outcome == "ok" and payload_pid is not None and payload_pid != proc.pid
            assert isinstance(payload_stamp, dict) and payload_stamp["pid"] == payload_pid
            assert isinstance(payload_start, dict) and payload_start["process"]["pid"] == payload_pid
            assert proc.stdin is not None and proc.stdout is not None
            # Parent reads until EOF on stdout BEFORE writing to stdin; deadlocks if wrapper kept fd 1 open!
            assert proc.stdout.read() == "ready\n"
            proc.stdin.write("ping\n")
            proc.stdin.flush()
            proc.stdin.close()
            assert proc.wait(timeout=10) == 0
            assert done_marker.read_text(encoding="utf-8") == "ack:ping"
        finally:
            confirmed = subreaper.stop_linux_subreaper_process(
                proc, control_w, cleanup_r=cleanup_r, payload_pid=payload_pid, payload_stamp=payload_stamp,
            )
            assert confirmed is True
            proc.wait(timeout=10)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux per-attempt subreaper requires Linux")
def test_linux_subreaper_preserves_term_grace_for_adopted_child_after_leader_exits(tmp_path):
    # A leader exiting promptly on SIGTERM must not cut short SIGTERM grace for adopted descendants.
    ready_file = tmp_path / "child_ready"
    flushed_file = tmp_path / "child_flushed"
    child_code = (
        "import signal, sys, time; from pathlib import Path\n"
        f"flushed = Path({str(flushed_file)!r})\n"
        "def on_term(_s, _f):\n"
        "    time.sleep(0.12)\n"
        "    flushed.write_text('adopted-child-flushed', encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, on_term)\n"
        f"Path({str(ready_file)!r}).write_text('ready', encoding='utf-8')\n"
        "time.sleep(30)\n"
    )
    leader_code = (
        "import signal, subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}], start_new_session=True)\n"
        "signal.signal(signal.SIGTERM, lambda _s, _f: sys.exit(0))\n"
        "time.sleep(30)\n"
    )
    res = processes.run(
        [sys.executable, "-c", leader_code],
        tmp_path,
        tmp_path / "out-child-grace",
        10,
        stop_requested=ready_file.exists,
    )
    assert res["status"] == "cancelled"
    assert flushed_file.read_text(encoding="utf-8") == "adopted-child-flushed"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux per-attempt subreaper requires Linux")
def test_linux_subreaper_payload_identity_and_abnormal_wrapper_fallback(tmp_path, monkeypatch):
    import signal

    # Parent shutdown wait exceeds wrapper reap timeout, direct_child_start records
    # payload PID (while process-leader.json records wrapper PID), and abnormal wrapper death triggers fallback kill.
    assert subreaper._SUBREAPER_SHUTDOWN_SECONDS > (
        process_tree._GRACEFUL_DESCENDANT_SHUTDOWN_SECONDS + subreaper_child._SUBREAPER_REAP_TIMEOUT_SECONDS
    )
    pid_file = tmp_path / "payload.pid"
    out = tmp_path / "out-ident"
    res = processes.run(
        [sys.executable, "-c", f"import os; from pathlib import Path; Path({str(pid_file)!r}).write_text(str(os.getpid()))"],
        tmp_path,
        out,
        10,
        observe_direct_child_start=True,
        record_leader=True,
    )
    assert res["status"] == "succeeded"
    actual_payload_pid = int(pid_file.read_text(encoding="utf-8"))
    assert res["direct_child_start"]["process"]["pid"] == actual_payload_pid
    leader_doc = json.loads((out / "process-leader.json").read_text(encoding="utf-8"))
    assert leader_doc["leader"]["pid"] != actual_payload_pid

    # Abnormal wrapper death (SIGKILL wrapper directly): _stop_linux_subreaper must detect unconfirmed cleanup
    # and run parent fallback to terminate the stranded payload process group.
    with (tmp_path / "stderr-abn.txt").open("w", encoding="utf-8") as stderr_file:
        proc, control_w, cleanup_r, outcome, payload_pid, payload_stamp, _ = subreaper.spawn_linux_subreaper_process(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            tmp_path,
            None,
            stdin_handle=subprocess.DEVNULL,
            stdout_handle=subprocess.DEVNULL,
            stderr_handle=stderr_file,
            lock_fd=None,
            deadline=time.monotonic() + 10.0,
        )
        assert outcome == "ok" and payload_pid is not None
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
        confirmed = subreaper.stop_linux_subreaper_process(
            proc, control_w, cleanup_r=cleanup_r, payload_pid=payload_pid, payload_stamp=payload_stamp,
        )
        assert confirmed is False
        deadline = time.monotonic() + 5.0

        def _alive_non_zombie(pid: int) -> bool:
            try:
                stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            except OSError:
                return False
            after_comm = stat_text.rsplit(")", 1)[-1].split()
            return bool(after_comm) and after_comm[0] != "Z"

        while time.monotonic() < deadline and _alive_non_zombie(payload_pid):
            time.sleep(0.02)
        assert not _alive_non_zombie(payload_pid)

    # Killing the wrapper AFTER parent sends 'G' and BEFORE payload PID ack preserves subtree_cleanup="unconfirmed"
    # and never strands a live payload (kernel PR_SET_PDEATHSIG terminates the payload atomically).
    post_go_pid_file = tmp_path / "post_go_payload.pid"
    real_write = os.write
    killed_after_go = [False]
    real_popen = subprocess.Popen
    wrapper_proc_box: list[subprocess.Popen] = []

    def spy_popen(*args, **kwargs):
        p = real_popen(*args, **kwargs)
        wrapper_proc_box.append(p)
        return p

    def kill_wrapper_after_go(fd: int, data: bytes) -> int:
        written = real_write(fd, data)
        if data == b"G" and not killed_after_go[0] and wrapper_proc_box:
            killed_after_go[0] = True
            os.kill(wrapper_proc_box[-1].pid, signal.SIGKILL)
        return written

    with monkeypatch.context() as mp:
        mp.setattr(subprocess, "Popen", spy_popen)
        mp.setattr(os, "write", kill_wrapper_after_go)
        res_post_go = processes.run(
            [
                sys.executable, "-c",
                f"import os, time; from pathlib import Path; Path({str(post_go_pid_file)!r}).write_text(str(os.getpid())); time.sleep(30)",
            ],
            tmp_path,
            tmp_path / "out-post-go-kill",
            10.0,
        )
    assert killed_after_go[0] is True
    assert res_post_go["status"] == "failed"
    assert res_post_go.get("subtree_cleanup") == "unconfirmed"
    if post_go_pid_file.exists():
        stranded_pid = int(post_go_pid_file.read_text(encoding="utf-8"))
        dl = time.monotonic() + 3.0
        while time.monotonic() < dl and _alive_non_zombie(stranded_pid):
            time.sleep(0.02)
        assert not _alive_non_zombie(stranded_pid)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux per-attempt subreaper requires Linux")
def test_linux_subreaper_cancellation_allows_graceful_sigterm_flush_and_reaps_zombies(tmp_path):
    # Adopted zombies are reaped during supervision, and cancel delivers SIGTERM grace first.
    ready_file = tmp_path / "ready"
    flushed_file = tmp_path / "flushed"
    payload = (
        "import os, signal, subprocess, sys, time; from pathlib import Path\n"
        f"flushed = Path({str(flushed_file)!r})\n"
        "def on_term(_s, _f):\n"
        "    flushed.write_text('graceful-flush')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, on_term)\n"
        # Spawn a short-lived grandchild whose parent exits immediately, reparenting it to the subreaper.
        "middle = subprocess.Popen([sys.executable, '-c', "
        "\"import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'pass'], start_new_session=True)\"])\n"
        "middle.wait()\n"
        "time.sleep(0.2)\n"
        f"Path({str(ready_file)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(30)\n"
    )
    stop_flag = [False]

    def stop_requested() -> bool:
        if ready_file.exists():
            stop_flag[0] = True
        return stop_flag[0]

    res = processes.run(
        [sys.executable, "-c", payload],
        tmp_path,
        tmp_path / "grace-out",
        15,
        stop_requested=stop_requested,
    )
    assert res["status"] == "cancelled"
    assert res["returncode"] == 0
    assert flushed_file.read_text(encoding="utf-8") == "graceful-flush"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux per-attempt subreaper requires Linux")
def test_linux_subreaper_hardening_invariants(tmp_path, monkeypatch):
    import signal

    # Wrapper ignores poisoned ambient PYTHONPATH and PYTHONHOME via -I isolated bootstrap.
    decoy_root = tmp_path / "decoy-env"
    decoy_pkg = decoy_root / "ergora" / "runtime"
    decoy_pkg.mkdir(parents=True)
    pwn_env = tmp_path / "pwn_env.txt"
    (decoy_root / "ergora" / "__init__.py").write_text("", encoding="utf-8")
    (decoy_pkg / "__init__.py").write_text("", encoding="utf-8")
    (decoy_pkg / "processes.py").write_text(
        f"from pathlib import Path; Path({str(pwn_env)!r}).write_text('pwned')\n",
        encoding="utf-8",
    )
    with monkeypatch.context() as mp:
        mp.setenv("PYTHONPATH", str(decoy_root))
        mp.setenv("PYTHONHOME", str(decoy_root))
        assert os.environ.get("PYTHONHOME") == str(decoy_root)
        assert "PYTHONPATH" not in subreaper._subreaper_wrapper_env()
        assert "PYTHONHOME" not in subreaper._subreaper_wrapper_env()
        res_iso = processes.run(
            [sys.executable, "-c", "print('isolated-ok')"],
            tmp_path,
            tmp_path / "out-iso",
            10,
            env={"PATH": os.environ.get("PATH", "")},
        )
    assert res_iso["status"] == "succeeded" and not pwn_env.exists()

    # Fatal signal outside SIGTERM/SIGKILL (e.g. SIGSEGV) preserves negative returncode without core dump.
    segv_cwd = tmp_path / "segv-cwd"
    segv_cwd.mkdir()
    pkg_root = Path(processes.__file__).resolve().parents[2]
    pre_pkg_cores = set(pkg_root.glob("core*"))
    res_segv = processes.run(
        [
            sys.executable,
            "-c",
            "import os, resource, signal; resource.setrlimit(resource.RLIMIT_CORE, (0, 0)); "
            "os.kill(os.getpid(), signal.SIGSEGV)",
        ],
        segv_cwd,
        tmp_path / "out-segv",
        10,
    )
    assert res_segv["status"] == "failed" and res_segv["returncode"] == -int(signal.SIGSEGV)
    assert list(segv_cwd.glob("core*")) == []
    assert set(pkg_root.glob("core*")) == pre_pkg_cores

    # Delegating subprocess.Popen wrapper still uses the Linux subreaper path and reaps detached grandchildren.
    real_popen = processes.subprocess.Popen
    wrapper_calls = []

    def delegating_popen(*args, **kwargs):
        wrapper_calls.append(args[0] if args else kwargs.get("args"))
        return real_popen(*args, **kwargs)

    wrapped_gc_file = tmp_path / "wrapped_gc.json"
    wrapped_gc = (
        "import json, os, time; from pathlib import Path; "
        "fields = Path(f'/proc/{os.getpid()}/stat').read_text().rsplit(')', 1)[1].split(); "
        "boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip(); "
        f"Path({str(wrapped_gc_file)!r}).write_text(json.dumps({{'pid': os.getpid(), 'start_ticks': fields[19], 'boot_id': boot}})); "
        "time.sleep(30)"
    )
    wrapped_parent = (
        "import subprocess, sys, time\nfrom pathlib import Path\n"
        f"subprocess.Popen([sys.executable, '-c', {wrapped_gc!r}], start_new_session=True)\n"
        f"while not Path({str(wrapped_gc_file)!r}).exists():\n"
        "    time.sleep(0.01)\n"
    )
    with monkeypatch.context() as mp:
        mp.setattr(processes.subprocess, "Popen", delegating_popen)
        res_wrap = processes.run([sys.executable, "-c", wrapped_parent], tmp_path, tmp_path / "out-wrap", 10)
    assert res_wrap["status"] == "succeeded"
    assert wrapper_calls and "-I" in wrapper_calls[0]
    assert wrapped_gc_file.exists()
    assert not _pid_present_same_identity(json.loads(wrapped_gc_file.read_text(encoding="utf-8")))

    # Already-expired deadline rejects admission before spawn, and unsupervised stdio_exchange is rejected.
    expired_spawned = []
    with monkeypatch.context() as mp:
        mp.setattr(processes.subprocess, "Popen", lambda *a, **kw: expired_spawned.append(a))
        res_exp = processes.run(
            [sys.executable, "-c", "pass"], tmp_path, tmp_path / "out-exp", 10, deadline=time.monotonic() - 1.0,
        )
    assert res_exp["status"] == "timed_out" and res_exp["returncode"] is None and not expired_spawned
    with pytest.raises(ValueError, match="supervised process owner"):
        processes.run(
            [sys.executable, "-c", "pass"], tmp_path, tmp_path / "out-stdio-unsup", 10,
            stdio_exchange=lambda _p, _o: None,
        )

    # Zero exit with missing cleanup acknowledgement (no cancellation) reports status='failed' and unconfirmed cleanup.
    real_stop = subreaper.stop_linux_subreaper_process

    def unconfirmed_stop(proc, control_w, *, cleanup_r=None, payload_pid=None, payload_stamp=None):
        real_stop(proc, control_w, cleanup_r=cleanup_r, payload_pid=payload_pid, payload_stamp=payload_stamp)
        return False

    with monkeypatch.context() as mp:
        mp.setattr(subreaper, 'stop_linux_subreaper_process', unconfirmed_stop)
        res_unconf = processes.run(
            [sys.executable, "-c", "pass"], tmp_path, tmp_path / "out-unconf-zero", 10,
        )
    assert res_unconf["returncode"] == 0
    assert res_unconf["status"] == "failed"
    assert res_unconf.get("subtree_cleanup") == "unconfirmed"

    # Post-spawn exception during lifecycle recording waits for the detached grandchild readiness barrier,
    # then synchronously kills and reaps it (no live PID and no zombie) before propagating the error.
    grandchild_pid_file = tmp_path / "post_spawn_gc.json"
    out_cb = tmp_path / "out-cb-exc"

    def explode_lifecycle(*_args, **_kwargs) -> None:
        wait_until = time.monotonic() + 5.0
        while not grandchild_pid_file.exists() and time.monotonic() < wait_until:
            time.sleep(0.01)
        assert grandchild_pid_file.exists(), "Grandchild readiness marker must be observed before injecting failure"
        raise RuntimeError("lifecycle exploded after spawn")

    gc_script = (
        "import json, os, time; from pathlib import Path; "
        "fields = Path(f'/proc/{os.getpid()}/stat').read_text().rsplit(')', 1)[1].split(); "
        "boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip(); "
        f"Path({str(grandchild_pid_file)!r}).write_text(json.dumps({{'pid': os.getpid(), 'start_ticks': fields[19], 'boot_id': boot}})); "
        "time.sleep(30)"
    )
    parent_script = (
        f"import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {gc_script!r}], start_new_session=True); "
        "time.sleep(30)"
    )
    stop_confirmed: list[bool] = []
    real_stop_cb = subreaper.stop_linux_subreaper_process

    def spying_stop(*args, **kwargs):
        res = real_stop_cb(*args, **kwargs)
        stop_confirmed.append(res)
        return res

    with monkeypatch.context() as mp:
        mp.setattr(subreaper, 'stop_linux_subreaper_process', spying_stop)
        with pytest.raises(RuntimeError, match="lifecycle exploded"):
            processes.run(
                [sys.executable, "-c", parent_script],
                tmp_path,
                out_cb,
                10,
                record_leader=True,
                poll_progress=explode_lifecycle,
            )
    assert stop_confirmed == [True]
    assert grandchild_pid_file.exists()
    assert not _pid_present_same_identity(json.loads(grandchild_pid_file.read_text(encoding="utf-8")))

    # Expired absolute deadline carried into wrapper aborts before payload Popen (zero payload side effect).
    never_ran_marker = tmp_path / "should_not_run.txt"
    real_read_startup = subreaper._read_startup_pipe

    def wait_for_wrapper_abort(startup_r: int, _deadline: float | None, **kwargs):
        return real_read_startup(startup_r, time.monotonic() + 5.0, **kwargs)

    with (
        monkeypatch.context() as mp,
        (tmp_path / "stderr-exp-wrap.txt").open("w", encoding="utf-8") as stderr_file,
    ):
        mp.setattr(subreaper, "_read_startup_pipe", wait_for_wrapper_abort)
        proc_exp, cw_exp, cr_exp, outcome_exp, pid_exp, _, _ = subreaper.spawn_linux_subreaper_process(
            [sys.executable, "-c", f"from pathlib import Path; Path({str(never_ran_marker)!r}).write_text('ran')"],
            tmp_path,
            None,
            stdin_handle=subprocess.DEVNULL,
            stdout_handle=subprocess.DEVNULL,
            stderr_handle=stderr_file,
            lock_fd=None,
            deadline=time.monotonic() - 1.0,
        )
        try:
            assert outcome_exp == "timed_out" and pid_exp is None
        finally:
            confirmed_exp = subreaper.stop_linux_subreaper_process(proc_exp, cw_exp, cleanup_r=cr_exp)
            proc_exp.wait(timeout=5)
    assert confirmed_exp is True
    assert not never_ran_marker.exists()

    # Cancellation arriving during the startup handshake closes control_w before Popen and confirms cleanup.
    cancel_marker = tmp_path / "should_not_run_on_cancel.txt"
    stop_calls = [0]

    def cancel_during_handshake() -> bool:
        stop_calls[0] += 1
        # Call 1 is processes.run()'s pre-spawn check (False); call 2 is inside _read_startup_pipe (True).
        return stop_calls[0] >= 2

    res_startup_cancel = processes.run(
        [sys.executable, "-c", f"from pathlib import Path; Path({str(cancel_marker)!r}).write_text('ran')"],
        tmp_path,
        tmp_path / "out-startup-cancel",
        10.0,
        stop_requested=cancel_during_handshake,
    )
    assert res_startup_cancel["status"] == "cancelled"
    assert "subtree_cleanup" not in res_startup_cancel
    assert not cancel_marker.exists()

    # Cancellation arriving AFTER wrapper signals readiness (right at the parent's explicit 'G' launch cutoff)
    # blocks payload Popen deterministically with confirmed cleanup and zero payload side effect.
    cutoff_marker = tmp_path / "should_not_run_at_cutoff.txt"
    ready_seen = [False]
    real_parse_frame = subreaper._parse_startup_frame

    def spy_parse_frame(raw: bytes):
        parsed = real_parse_frame(raw)
        if parsed.get("ready") is True:
            ready_seen[0] = True
        return parsed

    with monkeypatch.context() as mp:
        mp.setattr(subreaper, "_parse_startup_frame", spy_parse_frame)
        res_cutoff_cancel = processes.run(
            [sys.executable, "-c", f"from pathlib import Path; Path({str(cutoff_marker)!r}).write_text('ran')"],
            tmp_path,
            tmp_path / "out-cutoff-cancel",
            10.0,
            stop_requested=lambda: ready_seen[0],
        )
    assert ready_seen[0] is True
    assert res_cutoff_cancel["status"] == "cancelled"
    assert "subtree_cleanup" not in res_cutoff_cancel
    assert not cutoff_marker.exists()

    # Relative timeout is shared across startup and execution (not spent twice).
    real_spawn = subreaper.spawn_linux_subreaper_process

    def slow_spawn(*args, **kwargs):
        time.sleep(0.35)
        return real_spawn(*args, **kwargs)

    t0 = time.monotonic()
    with monkeypatch.context() as mp:
        mp.setattr(subreaper, 'spawn_linux_subreaper_process', slow_spawn)
        res_budget = processes.run([sys.executable, "-c", "import time; time.sleep(0.5)"], tmp_path, tmp_path / "out-budget", 0.55)
    elapsed = time.monotonic() - t0
    assert res_budget["status"] == "timed_out" and elapsed < 2.0

    # _stop_linux_subreaper always closes cleanup_r even when the wrapper times out.
    r_fd, w_fd = os.pipe()
    try:
        class HangingProc:
            pid = 999_999_999
            def poll(self):
                return None
            def wait(self, timeout=None):
                raise subprocess.TimeoutExpired("fake", timeout or 0)
        assert subreaper.stop_linux_subreaper_process(HangingProc(), None, cleanup_r=r_fd) is False  # type: ignore[arg-type]
        with pytest.raises(OSError):
            os.fstat(r_fd)
    finally:
        os.close(w_fd)

    # Inherited SIGCHLD=SIG_IGN preserves exact payload exit codes (both 0 and non-zero 7) via the cleanup receipt.
    sigchld_script = (
        "import signal, sys; from pathlib import Path; "
        "from ergora.runtime import processes; "
        "signal.signal(signal.SIGCHLD, signal.SIG_IGN); "
        f"res0 = processes.run([sys.executable, '-c', 'print(42)'], Path({str(tmp_path)!r}), Path({str(tmp_path / 'out-sigchld')!r}), 10.0); "
        "assert res0['status'] == 'succeeded' and res0['returncode'] == 0, res0; "
        f"res7 = processes.run([sys.executable, '-c', 'raise SystemExit(7)'], Path({str(tmp_path)!r}), Path({str(tmp_path / 'out-sigchld-fail')!r}), 10.0); "
        "assert res7['status'] == 'failed' and res7['returncode'] == 7, res7"
    )
    proc_sig = subprocess.run([sys.executable, "-c", sigchld_script], capture_output=True, text=True, timeout=20, check=False)
    assert proc_sig.returncode == 0, proc_sig.stderr

    # Startup handshake honors min(wall_timeout, inactivity_timeout) and reports timeout_reason='inactivity'.
    t_inact = time.monotonic()
    real_read_pipe = subreaper._read_startup_pipe

    def stalled_startup(fd, dl, **kw):
        assert dl is not None
        return real_read_pipe(fd, min(dl, time.monotonic() + 0.05), **kw)

    with monkeypatch.context() as mp:
        mp.setattr(subreaper, "_read_startup_pipe", stalled_startup)
        res_inact = processes.run(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            tmp_path,
            tmp_path / "out-inact-startup",
            600.0,
            inactivity_timeout=0.3,
        )
    assert res_inact["status"] == "timed_out" and res_inact.get("timeout_reason") == "inactivity"
    assert (time.monotonic() - t_inact) < 5.0

    # Post-'G' wrapper death (aborted_unconfirmed) persists process-leader.json and negative process-exited.json.
    out_abort = tmp_path / "out-abort-durable"
    real_os_write = os.write
    killed_once = [False]

    def kill_wrapper_after_go(fd: int, data: bytes) -> int:
        written = real_os_write(fd, data)
        if data == b"G" and not killed_once[0]:
            killed_once[0] = True
            leader_file = out_abort / "process-leader.json"
            assert leader_file.exists(), "process-leader.json must be persisted before launch go-ahead"
            leader_doc = json.loads(leader_file.read_text(encoding="utf-8"))
            assert leader_doc.get("subreaper") is True
            process_identity.signal_verified_leader_pidfd(leader_doc["leader"], int(signal.SIGKILL))
        return written

    with monkeypatch.context() as mp:
        mp.setattr(os, "write", kill_wrapper_after_go)
        res_abort = processes.run(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            tmp_path,
            out_abort,
            10.0,
            record_leader=True,
        )
    assert res_abort["status"] == "failed" and res_abort.get("subtree_cleanup") == "unconfirmed"
    exited_abort = json.loads((out_abort / "process-exited.json").read_text(encoding="utf-8"))
    leader_abort = json.loads((out_abort / "process-leader.json").read_text(encoding="utf-8"))
    assert exited_abort["leader"] == leader_abort["leader"]
    assert exited_abort["pgid"] == leader_abort["pgid"]
    assert exited_abort["subtree_cleanup_confirmed"] is False

    # Workspace recovery honors subtree_cleanup_confirmed=False, rejects mismatched positive receipts,
    # signals live wrappers through pidfd (never raw os.kill), and repo helper propagates unconfirmed cleanup.
    from ergora.storage.state import State

    ws_state = State(tmp_path / "ws-rec-home")
    run_id = "0123456789abcdef"
    out_dir = ws_state.root / "runs" / run_id
    out_dir.mkdir(parents=True)
    (out_dir / "process-leader.json").write_text(
        json.dumps({"schema_version": 1, "kind": "unsupervised-process-leader", "leader": {"pid": 999_999}, "pgid": 999_999, "subreaper": True}),
        encoding="utf-8",
    )
    (out_dir / "process-exited.json").write_text(
        json.dumps({"schema_version": 1, "kind": "unsupervised-process-exited", "leader": {"pid": 999_999}, "pgid": 999_999, "returncode": -9, "subtree_cleanup_confirmed": False}),
        encoding="utf-8",
    )
    ok_ws, detail_ws = ws_recovery._check_writer_process_terminated(ws_state, "demo", run_id)
    assert ok_ws is False and "unconfirmed" in detail_ws

    run_id_mismatch = "fedcba9876543210"
    out_mismatch = ws_state.root / "runs" / run_id_mismatch
    out_mismatch.mkdir(parents=True)
    (out_mismatch / "process-leader.json").write_text(
        json.dumps({"schema_version": 1, "kind": "unsupervised-process-leader", "leader": {"pid": 888_888, "start_ticks": "200", "boot_id": "b"}, "pgid": 888_888, "subreaper": True}),
        encoding="utf-8",
    )
    (out_mismatch / "process-exited.json").write_text(
        json.dumps({"schema_version": 1, "kind": "unsupervised-process-exited", "leader": {"pid": 777_777, "start_ticks": "100", "boot_id": "b"}, "pgid": 777_777, "returncode": 0, "subtree_cleanup_confirmed": True}),
        encoding="utf-8",
    )
    ok_mis, detail_mis = ws_recovery._check_writer_process_terminated(ws_state, "demo", run_id_mismatch)
    assert ok_mis is False and "unconfirmed" in detail_mis

    pidfd_target = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        target_ident = process_identity.identity(pidfd_target.pid)
        assert process_identity.signal_verified_leader_pidfd(target_ident, int(signal.SIGTERM)) is True
        pidfd_target.wait(timeout=5.0)
        assert process_identity.signal_verified_leader_pidfd(target_ident, int(signal.SIGTERM)) is False
    finally:
        if pidfd_target.poll() is None:
            pidfd_target.kill()
            pidfd_target.wait(timeout=5.0)

    real_stop_ws = subreaper.stop_linux_subreaper_process

    def fake_unconfirmed_ws(proc, cw, *, cleanup_r=None, **kw):
        real_stop_ws(proc, cw, cleanup_r=cleanup_r, **kw)
        return False

    with monkeypatch.context() as mp:
        mp.setattr(subreaper, "stop_linux_subreaper_process", fake_unconfirmed_ws)
        ok_h, _, _, err_h = ws_helper._run_bounded_repo_helper(
            "import sys; sys.stdout.write('ok')", [], max_out_bytes=128, deadline=None, stop_requested=None,
        )
    assert ok_h is False and "unconfirmed" in err_h

    # Post-callback cancellation before 'G' vetoes payload launch while still confirming cleanup.
    cancel_after_leader = [False]
    cancel_marker = tmp_path / "post_cb_cancel.ran"
    real_write_rec = processes._write_lifecycle_record

    def cancel_on_leader_write(directory, name, payload):
        real_write_rec(directory, name, payload)
        if name == "process-leader.json":
            cancel_after_leader[0] = True

    cancel_out = tmp_path / "post-cb-cancel"
    with monkeypatch.context() as mp:
        mp.setattr(processes, "_write_lifecycle_record", cancel_on_leader_write)
        res_cb_cancel = processes.run(
            [sys.executable, "-c", f"open({str(cancel_marker)!r}, 'w').write('ran')"],
            tmp_path,
            cancel_out,
            timeout=10,
            stop_requested=lambda: cancel_after_leader[0],
            record_leader=True,
        )
    assert res_cb_cancel["status"] == "cancelled"
    assert not cancel_marker.exists()
    assert json.loads((cancel_out / "process-exited.json").read_text())["subtree_cleanup_confirmed"] is True

    # Failing identity() reconciliation with record_leader=True vetoes payload launch instead of launching unrecorded.
    nostamp_marker = tmp_path / "nostamp.ran"
    with monkeypatch.context() as mp:
        mp.setattr(process_identity, "identity", lambda _pid: (_ for _ in ()).throw(OSError("proc unavailable")))
        with pytest.raises(OSError, match="subreaper wrapper identity"):
            processes.run(
                [sys.executable, "-c", f"open({str(nostamp_marker)!r}, 'w').write('ran')"],
                tmp_path,
                tmp_path / "nostamp-out",
                timeout=10,
                record_leader=True,
            )
    assert not nostamp_marker.exists()

    # Ordinary payload startup failure (ENOENT) with record_leader=True writes confirmed exit record for recovery.
    enoent_id = "abcdef0123456789"
    enoent_out = ws_state.root / "runs" / enoent_id
    with pytest.raises(FileNotFoundError):
        processes.run(
            [str(tmp_path / "nonexistent-binary-xyz")],
            tmp_path,
            enoent_out,
            timeout=10,
            record_leader=True,
        )
    assert (enoent_out / "process-leader.json").exists()
    exited_enoent = json.loads((enoent_out / "process-exited.json").read_text())
    assert exited_enoent["subtree_cleanup_confirmed"] is True
    ok_enoent, _ = ws_recovery._check_writer_process_terminated(ws_state, "demo", enoent_id)
    assert ok_enoent is True

    # Unverified pidfd or missing pidfd never falls back to numeric os.kill, and mismatched stamp clears verified flag.
    kill_calls: list[tuple[int, int]] = []
    with monkeypatch.context() as mp:
        mp.setattr(os, "kill", lambda pid, sig: kill_calls.append((pid, sig)))
        fake_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            subreaper._signal_wrapper_safe(fake_proc, None, False, int(signal.SIGTERM))
            subreaper._signal_wrapper_safe(fake_proc, 999, False, int(signal.SIGTERM))
            st_check: dict[str, object] = {"pidfd_verified": True}
            subreaper._reconcile_wrapper_stamp(fake_proc, 999, st_check, {"wrapper_stamp": {"pid": -1}})
            assert st_check["pidfd_verified"] is False
        finally:
            fake_proc.wait(timeout=5.0)
    assert kill_calls == []

    # Interrupted _stop_linux_subreaper in run() does not double-close transferred subreaper FDs.
    closed_after_interrupt: list[int] = []
    stop_fds: list[int] = []
    interrupted_flag = [False]
    real_os_close = os.close

    def track_close(fd: int) -> None:
        if interrupted_flag[0]:
            closed_after_interrupt.append(fd)
        real_os_close(fd)

    real_stop_fn = subreaper.stop_linux_subreaper_process

    def interrupt_after_stop(proc, cw, **kw):
        if cw is not None:
            stop_fds.append(cw)
        if kw.get("cleanup_r") is not None:
            stop_fds.append(kw["cleanup_r"])
        real_stop_fn(proc, cw, **kw)
        interrupted_flag[0] = True
        raise KeyboardInterrupt("simulated cleanup interrupt")

    with monkeypatch.context() as mp:
        mp.setattr(subreaper, 'stop_linux_subreaper_process', interrupt_after_stop)
        mp.setattr(os, "close", track_close)
        with pytest.raises(KeyboardInterrupt, match="simulated cleanup interrupt"):
            processes.run([sys.executable, "-c", "pass"], tmp_path, tmp_path / "int-stop", timeout=10)
    assert stop_fds and set(stop_fds).isdisjoint(closed_after_interrupt)

    # Reconciliation failure (recycled PID / mismatched wrapper_stamp) vetoes launch when record_leader=True.
    mismatch_marker = tmp_path / "mismatch_stamp.ran"
    with monkeypatch.context() as mp:
        mp.setattr(process_identity, "identity", lambda _pid: {"pid": -1, "start_ticks": "0", "boot_id": "x"})
        with pytest.raises(OSError, match="Unable to verify subreaper wrapper identity"):
            processes.run(
                [sys.executable, "-c", f"open({str(mismatch_marker)!r}, 'w').write('ran')"],
                tmp_path,
                tmp_path / "mismatch-stamp-out",
                timeout=10,
                record_leader=True,
            )
    assert not mismatch_marker.exists()

    # Surviving wrapper durably publishes confirmed process-exited.json on controller crash so recovery succeeds.
    crash_id = "1122334455667788"
    crash_out = ws_state.root / "runs" / crash_id
    crash_out.mkdir(parents=True)
    wrapper_recorded: list[tuple[int, dict[str, object] | None]] = []

    def save_leader_only(wpid: int, wstamp: dict[str, object] | None) -> None:
        wrapper_recorded.append((wpid, wstamp))
        assert wstamp is not None
        (crash_out / "process-leader.json").write_text(
            json.dumps({
                "schema_version": 1,
                "kind": "unsupervised-process-leader",
                "leader": wstamp,
                "pgid": wpid,
                "subreaper": True,
            }),
            encoding="utf-8",
        )

    proc_c, cw_c, cr_c, out_c, _, _, _ = subreaper.spawn_linux_subreaper_process(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        tmp_path,
        dict(os.environ),
        stdin_handle=subprocess.DEVNULL,
        stdout_handle=subprocess.DEVNULL,
        stderr_handle=subprocess.DEVNULL,
        lock_fd=None,
        deadline=time.monotonic() + 10.0,
        on_wrapper_ready=save_leader_only,
        exit_record_path=str(crash_out / "process-exited.json"),
    )
    assert out_c == "ok" and wrapper_recorded
    # Simulate controller death without writing process-exited.json from parent: close control_w and wait for wrapper.
    assert cw_c is not None
    os.close(cw_c)
    try:
        proc_c.wait(timeout=10.0)
    finally:
        os.close(cr_c)
    assert (crash_out / "process-exited.json").exists()
    ok_crash, _ = ws_recovery._check_writer_process_terminated(ws_state, "demo", crash_id)
    assert ok_crash is True

    # Detached spawn reinitializes cleanly after child reset and cleans up abandoned spawns on timeout.
    detached_spawn._reset_detached_spawner_in_child()
    p_det, cw_det, cr_det, out_det, _, _, _ = detached_spawn.spawn_linux_subreaper_detached(
        [sys.executable, "-c", "pass"],
        tmp_path,
        dict(os.environ),
        stdin_handle=subprocess.DEVNULL,
        stdout_handle=subprocess.DEVNULL,
        stderr_handle=subprocess.DEVNULL,
        lock_fd=None,
        deadline=time.monotonic() + 10.0,
    )
    assert out_det == "ok"
    assert subreaper.stop_linux_subreaper_process(p_det, cw_det, cleanup_r=cr_det) is True
    p_det.wait(timeout=5.0)
    with pytest.raises(TimeoutError, match="detached spawn timed out"):
        detached_spawn.spawn_linux_subreaper_detached(
            [sys.executable, "-c", "pass"],
            tmp_path,
            dict(os.environ),
            stdin_handle=subprocess.DEVNULL,
            stdout_handle=subprocess.DEVNULL,
            stderr_handle=subprocess.DEVNULL,
            lock_fd=None,
            deadline=time.monotonic() - 1.0,
        )
