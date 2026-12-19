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

from ergora._paths import IMPORT_ROOT
from ergora.autopilot.workspace.execution import helper as ws_helper
from ergora.autopilot.workspace.execution import recovery as ws_recovery
from ergora.runtime.process import (
    detached_spawn,
    process_identity,
    process_streams,
    process_tree,
    processes,
    subreaper,
    subreaper_child,
    windows_command,
)
from ergora.storage.state import State, file_lock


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
        'import sys,time,json;from pathlib import Path;from ergora.runtime.process import processes;'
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
    assert cli.main([*prefix, 'workflow', 'plumbing', 'agent', 'run', 'demo', 'reviewer', '--prompt', str(prompt)]) == 0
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

    monkeypatch.setitem(sys.modules, 'ergora.runtime.process.windows_job', SimpleNamespace(Job=Job))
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
    monkeypatch.setitem(sys.modules, 'ergora.runtime.process.windows_job', SimpleNamespace(Job=lambda: nullcontext(job)))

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
    controller = ('from pathlib import Path;import sys;from ergora.runtime.process import processes;'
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
    from ergora.runtime.process.windows_job import Job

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
def test_supervised_reap_runs_even_if_stdio_close_raises(tmp_path):
    # Both cleanup phases own every child of the supervisor. Keep pytest's forkserver outside it.
    model = (
        'import signal,subprocess,sys;signal.signal(signal.SIGTERM, signal.SIG_IGN);'
        'print(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"]).pid)'
    )
    controller = """
import json, sys
from pathlib import Path
from ergora.runtime.process import processes

closed = []
class BrokenStream:
    def __init__(self, stream):
        self.stream = stream
    def close(self):
        self.stream.close()
        closed.append(self.stream.closed)
        raise BrokenPipeError('pipe closed')

def exchange(proc, output):
    output.write(proc.stdout.readline())
    proc.stdin, proc.stdout = BrokenStream(proc.stdin), BrokenStream(proc.stdout)

root = Path(sys.argv[1])
result = processes.run([sys.executable, '-c', sys.argv[2]], root, root / 'output', 5,
                       supervised=True, record_lifecycle=True, stdio_exchange=exchange)
print(json.dumps([result['status'], closed]))
"""
    done = subprocess.run([sys.executable, '-c', controller, str(tmp_path), model],
                          capture_output=True, text=True, timeout=10)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == ['succeeded', [True, True]]
    cleanup = json.loads((tmp_path / 'output/process-cleanup.json').read_bytes())
    descendant, = cleanup['descendants']
    assert descendant['wait_pid'] == int((tmp_path / 'output/stdout.txt').read_text())
    assert os.waitstatus_to_exitcode(descendant['wait_status']) == -signal.SIGKILL
    assert cleanup['remaining_children'] == []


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


_linux_subreaper = pytest.mark.skipif(sys.platform != "linux", reason="Linux per-attempt subreaper requires Linux")


def _spawn_setsid_child(pid_file, body="time.sleep(30)", *, scrub_env=False):
    """Build a parent script whose detached child publishes its own complete /proc identity."""
    child = (
        "import json, os, time; from pathlib import Path\n"
        "fields = Path(f'/proc/{os.getpid()}/stat').read_text().rsplit(')', 1)[1].split()\n"
        "boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()\n"
        f"stamp = Path({str(pid_file)!r})\n"
        "pending = stamp.with_suffix('.tmp')\n"
        "pending.write_text(json.dumps({'pid': os.getpid(), 'start_ticks': fields[19], 'boot_id': boot}))\n"
        "pending.replace(stamp)\n"
        f"{body}\n"
    )
    prefix = ["/usr/bin/env", "-i"] if scrub_env else []
    return (
        "import subprocess, sys, time; from pathlib import Path\n"
        f"subprocess.Popen([*{prefix!r}, sys.executable, '-c', {child!r}], start_new_session=True)\n"
    )


def _wait_for_stamp(pid_file):
    return f"while not Path({str(pid_file)!r}).exists(): time.sleep(0.01)\n"


def _run_payload(tmp_path: Path, code: str, timeout: float = 10, **kwargs):
    return processes.run([sys.executable, "-c", code], tmp_path, tmp_path / "out", timeout, **kwargs)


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


@_linux_subreaper
@pytest.mark.parametrize("trigger,expected_status", [
    ("timeout", "timed_out"), ("normal", "succeeded"), ("cancel", "cancelled"),
], ids=["timeout", "normal", "cancel"])
def test_linux_subreaper_reaps_setsid_env_scrubbed_grandchild(tmp_path, trigger, expected_status):
    pid_file = tmp_path / "grandchild.json"
    late = tmp_path / "late.txt"
    child = _spawn_setsid_child(pid_file, f"time.sleep(15); Path({str(late)!r}).write_text('leaked')", scrub_env=True)
    child += _wait_for_stamp(pid_file)
    if trigger != "normal":
        child += "time.sleep(20)"
    result = _run_payload(
        tmp_path, child, 1.5 if trigger == "timeout" else 10,
        stop_requested=pid_file.exists if trigger == "cancel" else None,
    )
    assert pid_file.exists()
    grandchild_id = json.loads(pid_file.read_text(encoding="utf-8"))
    assert result["status"] == expected_status
    assert not _pid_present_same_identity(grandchild_id)
    assert not late.exists()


@_linux_subreaper
def test_linux_subreaper_reaps_multilevel_setsid_descendants(tmp_path):
    pids_dir = tmp_path / "pids"
    pids_dir.mkdir()
    grandchild = _spawn_setsid_child(pids_dir / "gg.json", "time.sleep(20)", scrub_env=True)
    child = _spawn_setsid_child(pids_dir / "g.json", grandchild + "time.sleep(20)")
    child += _wait_for_stamp(pids_dir / "gg.json") + "time.sleep(20)"
    result = _run_payload(tmp_path, child, 1.5)
    assert result["status"] == "timed_out"
    for name in ("g.json", "gg.json"):
        ident = json.loads((pids_dir / name).read_text(encoding="utf-8"))
        assert not _pid_present_same_identity(ident)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux PR_SET_PDEATHSIG subreaper safety requires Linux")
def test_linux_subreaper_reaps_grandchild_when_parent_is_sigkilled(tmp_path):
    pid_file = tmp_path / "grandchild.json"
    child = _spawn_setsid_child(pid_file, scrub_env=True) + "time.sleep(30)"
    driver = (
        "import sys; from pathlib import Path; from ergora.runtime.process import processes; "
        f"processes.run([sys.executable, '-c', {child!r}], Path({str(tmp_path)!r}), Path({str(tmp_path / 'out')!r}), 30)"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(IMPORT_ROOT)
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
    cmd_a = _spawn_setsid_child(pid_a, "time.sleep(20)", scrub_env=True) + "time.sleep(20)"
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
    child = _spawn_setsid_child(pid_file, scrub_env=True) + "time.sleep(30)"
    driver = (
        "import sys; from pathlib import Path; from ergora.runtime.process import processes; "
        f"processes.run([sys.executable, '-c', {child!r}], Path({str(tmp_path)!r}), Path({str(out_dir)!r}), 30, record_leader=True)"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(IMPORT_ROOT)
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


def _install_decoy(root, marker):
    package = root / "ergora" / "runtime" / "process"
    package.mkdir(parents=True)
    (package.parent.parent / "__init__.py").touch()
    (package.parent / "__init__.py").touch()
    (package / "__init__.py").touch()
    for module in ("processes.py", "subreaper_child.py"):
        (package / module).write_text(f"from pathlib import Path; Path({str(marker)!r}).write_text('hijacked')\n", encoding="utf-8")


@_linux_subreaper
def test_linux_subreaper_ignores_malicious_cwd_package_and_resolves_relative_cwd_once(tmp_path, monkeypatch):
    pwn_marker = tmp_path / "pwned.txt"
    attempt_dir = tmp_path / "work"
    _install_decoy(attempt_dir, pwn_marker)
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


@_linux_subreaper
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


@_linux_subreaper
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


@_linux_subreaper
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


@_linux_subreaper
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


@_linux_subreaper
def test_linux_subreaper_ignores_ambient_python_paths(tmp_path, monkeypatch):
    decoy, marker = tmp_path / "decoy-env", tmp_path / "pwn_env.txt"
    _install_decoy(decoy, marker)
    for key in ("PYTHONPATH", "PYTHONHOME"):
        monkeypatch.setenv(key, str(decoy))
    assert os.environ["PYTHONHOME"] == str(decoy)
    assert {"PYTHONPATH", "PYTHONHOME"}.isdisjoint(subreaper._subreaper_wrapper_env())
    result = _run_payload(tmp_path, "print('isolated-ok')", env={"PATH": os.environ.get("PATH", "")})
    assert result["status"] == "succeeded"
    assert not marker.exists()


@_linux_subreaper
def test_linux_subreaper_reports_negative_fatal_signal_without_core(tmp_path):
    cwd = tmp_path / "segv-cwd"
    cwd.mkdir()
    old_cores = set(IMPORT_ROOT.glob("core*"))
    code = (
        "import os, resource, signal; resource.setrlimit(resource.RLIMIT_CORE, (0, 0)); "
        "os.kill(os.getpid(), signal.SIGSEGV)"
    )
    result = processes.run([sys.executable, "-c", code], cwd, tmp_path / "out-segv", 10)
    assert result["status"] == "failed" and result["returncode"] == -int(signal.SIGSEGV)
    assert not list(cwd.glob("core*"))
    assert set(IMPORT_ROOT.glob("core*")) == old_cores


@_linux_subreaper
def test_linux_subreaper_reaps_detached_grandchild_with_delegating_popen(tmp_path, monkeypatch):
    popen = subprocess.Popen
    calls = []

    def delegating_popen(*args, **kwargs):
        calls.append(args[0] if args else kwargs["args"])
        return popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", delegating_popen)
    stamp = tmp_path / "wrapped_gc.json"
    result = _run_payload(tmp_path, _spawn_setsid_child(stamp) + _wait_for_stamp(stamp))
    assert result["status"] == "succeeded"
    assert calls and "-I" in calls[0]
    assert not _pid_present_same_identity(json.loads(stamp.read_text(encoding="utf-8")))


@_linux_subreaper
def test_linux_subreaper_reaps_detached_grandchild_before_propagating_progress_error(tmp_path, monkeypatch):
    stamp = tmp_path / "post_spawn_gc.json"
    confirmations = []
    stop = subreaper.stop_linux_subreaper_process

    def explode_lifecycle():
        deadline = time.monotonic() + 5
        while not stamp.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert stamp.exists(), "Grandchild must start before injecting failure"
        raise RuntimeError("lifecycle exploded after spawn")

    def observe_stop(*args, **kwargs):
        confirmed = stop(*args, **kwargs)
        confirmations.append(confirmed)
        return confirmed

    monkeypatch.setattr(subreaper, "stop_linux_subreaper_process", observe_stop)
    parent = _spawn_setsid_child(stamp) + "time.sleep(30)"
    with pytest.raises(RuntimeError, match="lifecycle exploded"):
        _run_payload(tmp_path, parent, record_leader=True, poll_progress=explode_lifecycle)
    assert confirmations == [True]
    assert not _pid_present_same_identity(json.loads(stamp.read_text(encoding="utf-8")))


@_linux_subreaper
def test_linux_subreaper_expired_deadline_prevents_wrapper_spawn(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("Expired request reached Popen"))
    result = _run_payload(tmp_path, "pass", deadline=time.monotonic() - 1)
    assert result["status"] == "timed_out" and result["returncode"] is None


@_linux_subreaper
def test_linux_subreaper_rejects_unsupervised_stdio_exchange(tmp_path):
    with pytest.raises(ValueError, match="supervised process owner"):
        _run_payload(tmp_path, "pass", stdio_exchange=lambda _p, _o: None)


@pytest.fixture
def missing_cleanup_ack(monkeypatch):
    stop = subreaper.stop_linux_subreaper_process

    def lose_ack(*args, **kwargs):
        stop(*args, **kwargs)
        return False

    monkeypatch.setattr(subreaper, "stop_linux_subreaper_process", lose_ack)


@_linux_subreaper
def test_linux_subreaper_unconfirmed_cleanup_fails_even_on_zero_exit(tmp_path, missing_cleanup_ack):
    result = _run_payload(tmp_path, "pass")
    assert result["returncode"] == 0 and result["status"] == "failed"
    assert result["subtree_cleanup"] == "unconfirmed"


@_linux_subreaper
def test_linux_subreaper_repo_helper_propagates_unconfirmed_cleanup(missing_cleanup_ack):
    ok, _, _, error = ws_helper._run_bounded_repo_helper(
        "import sys; sys.stdout.write('ok')", [], max_out_bytes=128, deadline=None, stop_requested=None,
    )
    assert ok is False and "unconfirmed" in error


def _wrapper_options(timeout: float = 10, stderr=subprocess.DEVNULL) -> dict:
    return {
        "stdin_handle": subprocess.DEVNULL, "stdout_handle": subprocess.DEVNULL, "stderr_handle": stderr,
        "lock_fd": None, "deadline": time.monotonic() + timeout,
    }


@pytest.fixture
def launch_probe(tmp_path):
    marker = tmp_path / "payload.ran"
    return marker, f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')"


@_linux_subreaper
def test_linux_subreaper_wrapper_rejects_expired_deadline_before_payload_spawn(tmp_path, monkeypatch, launch_probe):
    marker, code = launch_probe
    read_startup = subreaper._read_startup_pipe

    def wait_for_wrapper_abort(fd, _deadline, **kwargs):
        return read_startup(fd, time.monotonic() + 5, **kwargs)

    monkeypatch.setattr(subreaper, "_read_startup_pipe", wait_for_wrapper_abort)
    with (tmp_path / "stderr-exp-wrap.txt").open("w", encoding="utf-8") as stderr:
        proc, control, cleanup, outcome, pid, _, _ = subreaper.spawn_linux_subreaper_process(
            [sys.executable, "-c", code], tmp_path, None, **_wrapper_options(-1, stderr),
        )
        try:
            assert outcome == "timed_out" and pid is None
        finally:
            confirmed = subreaper.stop_linux_subreaper_process(proc, control, cleanup_r=cleanup)
            proc.wait(timeout=5)
    assert confirmed is True
    assert not marker.exists()


@_linux_subreaper
@pytest.mark.parametrize("boundary,expected_events", [
    ("handshake", ["preflight", "handshake"]),
    ("ready", ["preflight", "handshake", "ready"]),
    ("leader-recorded", ["preflight", "handshake", "ready", "leader-recorded"]),
])
def test_linux_subreaper_cancellation_vetoes_launch(tmp_path, monkeypatch, launch_probe, boundary, expected_events):
    marker, code = launch_probe
    read = subreaper._read_startup_pipe
    parse = subreaper._parse_startup_frame
    record = processes._write_lifecycle_record
    write = os.write
    events = []

    def read_startup(*args, **kwargs):
        events.append("handshake")
        return read(*args, **kwargs)

    def parse_frame(raw):
        frame = parse(raw)
        if frame.get("ready") is True:
            events.append("ready")
        return frame

    def persist(directory, name, payload):
        record(directory, name, payload)
        if name == "process-leader.json":
            events.append("leader-recorded")

    def check_go(fd, data):
        assert data != b"G", "Cancellation must prevent the launch grant"
        return write(fd, data)

    def stop_requested():
        if not events:
            events.append("preflight")
            return False
        # The second poll occurs inside the startup pipe reader.
        return boundary == "handshake" or boundary in events

    monkeypatch.setattr(subreaper, "_read_startup_pipe", read_startup)
    monkeypatch.setattr(subreaper, "_parse_startup_frame", parse_frame)
    monkeypatch.setattr(processes, "_write_lifecycle_record", persist)
    monkeypatch.setattr(os, "write", check_go)
    recorded = boundary == "leader-recorded"
    result = _run_payload(tmp_path, code, stop_requested=stop_requested, record_leader=recorded)
    assert result["status"] == "cancelled" and "subtree_cleanup" not in result
    assert not marker.exists()
    assert events == expected_events
    if recorded:
        exited = json.loads((tmp_path / "out" / "process-exited.json").read_text())
        assert exited["subtree_cleanup_confirmed"] is True


@_linux_subreaper
@pytest.mark.parametrize("identity", [None, {"pid": -1, "start_ticks": "0", "boot_id": "x"}], ids=["unavailable", "recycled"])
def test_linux_subreaper_cannot_launch_without_verified_leader(tmp_path, monkeypatch, launch_probe, identity):
    marker, code = launch_probe

    def observe(_pid):
        if identity is None:
            raise OSError("proc unavailable")
        return identity

    monkeypatch.setattr(process_identity, "identity", observe)
    with pytest.raises(OSError, match="Unable to verify subreaper wrapper identity"):
        _run_payload(tmp_path, code, record_leader=True)
    assert not marker.exists()


@_linux_subreaper
def test_linux_subreaper_startup_spends_the_payload_timeout(tmp_path, monkeypatch):
    spawn = subreaper.spawn_linux_subreaper_process

    def slow_spawn(*args, **kwargs):
        time.sleep(0.35)
        return spawn(*args, **kwargs)

    monkeypatch.setattr(subreaper, "spawn_linux_subreaper_process", slow_spawn)
    start = time.monotonic()
    result = _run_payload(tmp_path, "import time; time.sleep(0.5)", 0.55)
    assert result["status"] == "timed_out" and time.monotonic() - start < 2


@_linux_subreaper
def test_linux_subreaper_startup_uses_the_shorter_inactivity_deadline(tmp_path, monkeypatch):
    read_startup = subreaper._read_startup_pipe

    def stalled_startup(fd, deadline, **kwargs):
        assert deadline is not None and deadline <= time.monotonic() + 0.3
        return read_startup(fd, min(deadline, time.monotonic() + 0.05), **kwargs)

    monkeypatch.setattr(subreaper, "_read_startup_pipe", stalled_startup)
    start = time.monotonic()
    result = _run_payload(tmp_path, "import time; time.sleep(5)", 600, inactivity_timeout=0.3)
    assert result["status"] == "timed_out" and result["timeout_reason"] == "inactivity"
    assert time.monotonic() - start < 5


@_linux_subreaper
def test_linux_subreaper_stop_closes_cleanup_pipe_when_wrapper_hangs():
    class HangingProc:
        pid = 999_999_999

        def poll(self):
            return None

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("fake", timeout or 0)

    reader, writer = os.pipe()
    try:
        assert subreaper.stop_linux_subreaper_process(HangingProc(), None, cleanup_r=reader) is False  # type: ignore[arg-type]
        with pytest.raises(OSError):
            os.fstat(reader)
    finally:
        os.close(writer)


@_linux_subreaper
def test_linux_subreaper_interrupted_stop_does_not_close_transferred_fds_again(tmp_path, monkeypatch):
    stop = subreaper.stop_linux_subreaper_process
    close = os.close
    transferred = set()
    closed_after_interrupt = set()

    def interrupt_after_stop(proc, control, **kwargs):
        stop(proc, control, **kwargs)
        transferred.update(fd for fd in (control, kwargs.get("cleanup_r")) if fd is not None)
        raise KeyboardInterrupt("simulated cleanup interrupt")

    def track_close(fd):
        if transferred:
            closed_after_interrupt.add(fd)
        close(fd)

    monkeypatch.setattr(subreaper, "stop_linux_subreaper_process", interrupt_after_stop)
    monkeypatch.setattr(os, "close", track_close)
    with pytest.raises(KeyboardInterrupt, match="simulated cleanup interrupt"):
        _run_payload(tmp_path, "pass")
    assert len(transferred) == 2 and transferred.isdisjoint(closed_after_interrupt)


@_linux_subreaper
def test_linux_subreaper_preserves_exit_codes_with_sigchld_ignored(tmp_path):
    script = (
        "import json, signal, sys; from pathlib import Path; from ergora.runtime.process import processes\n"
        "signal.signal(signal.SIGCHLD, signal.SIG_IGN)\n"
        "root = Path(sys.argv[1])\n"
        "for name, code in [('out-sigchld', 'print(42)'), ('out-sigchld-fail', 'raise SystemExit(7)')]:\n"
        "    result = processes.run([sys.executable, '-c', code], root, root / name, 10)\n"
        "    print(json.dumps([result['status'], result['returncode']]))\n"
    )
    proc = subprocess.run([sys.executable, "-c", script, str(tmp_path)], capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, proc.stderr
    assert [json.loads(line) for line in proc.stdout.splitlines()] == [["succeeded", 0], ["failed", 7]]


@_linux_subreaper
def test_linux_subreaper_death_after_go_records_unconfirmed_exit_for_original_leader(tmp_path, monkeypatch):
    output = tmp_path / "out"
    write = os.write
    leaders = []

    def kill_wrapper_after_go(fd, data):
        if data != b"G" or leaders:
            return write(fd, data)
        leader = json.loads((output / "process-leader.json").read_text(encoding="utf-8"))
        assert leader["subreaper"] is True
        leaders.append(leader)
        written = write(fd, data)
        assert process_identity.signal_verified_leader_pidfd(leader["leader"], int(signal.SIGKILL))
        return written

    monkeypatch.setattr(os, "write", kill_wrapper_after_go)
    result = _run_payload(tmp_path, "import time; time.sleep(5)", record_leader=True)
    assert result["status"] == "failed" and result["subtree_cleanup"] == "unconfirmed"
    exited = json.loads((output / "process-exited.json").read_text(encoding="utf-8"))
    assert leaders == [json.loads((output / "process-leader.json").read_text(encoding="utf-8"))]
    assert exited["leader"] == leaders[0]["leader"]
    assert exited["pgid"] == leaders[0]["pgid"]
    assert exited["subtree_cleanup_confirmed"] is False


@_linux_subreaper
def test_linux_subreaper_verified_pidfd_signals_live_generation_once():
    target = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        identity = process_identity.identity(target.pid)
        assert process_identity.signal_verified_leader_pidfd(identity, int(signal.SIGTERM)) is True
        target.wait(timeout=5)
        assert process_identity.signal_verified_leader_pidfd(identity, int(signal.SIGTERM)) is False
    finally:
        if target.poll() is None:
            target.kill()
            target.wait(timeout=5)


@_linux_subreaper
def test_linux_subreaper_unverified_pidfd_never_falls_back_to_numeric_kill(monkeypatch):
    calls = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: calls.append((pid, sig)))
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        for pidfd in (None, 999):
            subreaper._signal_wrapper_safe(proc, pidfd, False, int(signal.SIGTERM))
        state: dict[str, object] = {"pidfd_verified": True}
        subreaper._reconcile_wrapper_stamp(proc, 999, state, {"wrapper_stamp": {"pid": -1}})
        assert state["pidfd_verified"] is False
    finally:
        proc.wait(timeout=5)
    assert calls == []


@pytest.fixture
def workspace_state(tmp_path):
    return State(tmp_path / "ws-rec-home")


def _record_leader(output, leader):
    output.mkdir(parents=True)
    record = {
        "schema_version": 1, "kind": "unsupervised-process-leader",
        "leader": leader, "pgid": leader["pid"], "subreaper": True,
    }
    (output / "process-leader.json").write_text(json.dumps(record), encoding="utf-8")


@_linux_subreaper
@pytest.mark.parametrize("run_id,leader,exited,code,confirmed", [
    pytest.param("0123456789abcdef", {"pid": 999_999}, {"pid": 999_999}, -9, False, id="unconfirmed"),
    pytest.param("fedcba9876543210", {"pid": 888_888, "start_ticks": "200", "boot_id": "b"},
                 {"pid": 777_777, "start_ticks": "100", "boot_id": "b"}, 0, True, id="wrong-leader"),
])
def test_linux_subreaper_workspace_rejects_untrusted_exit_receipt(workspace_state, run_id, leader, exited, code, confirmed):
    output = workspace_state.root / "runs" / run_id
    _record_leader(output, leader)
    receipt = {
        "schema_version": 1, "kind": "unsupervised-process-exited",
        "leader": exited, "pgid": exited["pid"], "returncode": code, "subtree_cleanup_confirmed": confirmed,
    }
    (output / "process-exited.json").write_text(json.dumps(receipt), encoding="utf-8")
    ok, detail = ws_recovery._check_writer_process_terminated(workspace_state, "demo", run_id)
    assert ok is False and "unconfirmed" in detail


def _assert_workspace_recovered(state, output):
    assert (output / "process-leader.json").exists()
    exited = json.loads((output / "process-exited.json").read_text(encoding="utf-8"))
    assert exited["subtree_cleanup_confirmed"] is True
    ok, detail = ws_recovery._check_writer_process_terminated(state, "demo", output.name)
    assert ok is True, detail


@_linux_subreaper
def test_linux_subreaper_workspace_recovers_after_payload_enoent(tmp_path, workspace_state):
    output = workspace_state.root / "runs" / "abcdef0123456789"
    with pytest.raises(FileNotFoundError):
        processes.run([str(tmp_path / "nonexistent-binary-xyz")], tmp_path, output, timeout=10, record_leader=True)
    _assert_workspace_recovered(workspace_state, output)


@_linux_subreaper
def test_linux_subreaper_workspace_recovers_from_wrapper_receipt_after_controller_loss(tmp_path, workspace_state):
    output = workspace_state.root / "runs" / "1122334455667788"

    def save_leader_only(pid, stamp):
        assert stamp is not None and stamp["pid"] == pid
        _record_leader(output, stamp)

    proc, control, cleanup, outcome, *_ = subreaper.spawn_linux_subreaper_process(
        [sys.executable, "-c", "import time; time.sleep(10)"], tmp_path, dict(os.environ),
        on_wrapper_ready=save_leader_only, exit_record_path=str(output / "process-exited.json"), **_wrapper_options(),
    )
    try:
        assert outcome == "ok" and control is not None
        assert (output / "process-leader.json").exists()
        # Only EOF tells the wrapper the controller died. The controller never writes an exit receipt.
        os.close(control)
        control = None
        proc.wait(timeout=10)
        _assert_workspace_recovered(workspace_state, output)
    finally:
        subreaper.stop_linux_subreaper_process(proc, control, cleanup_r=cleanup)


@_linux_subreaper
def test_linux_subreaper_detached_spawner_restarts_then_rejects_expired_request(tmp_path):
    detached_spawn._reset_detached_spawner_in_child()
    spawn = detached_spawn.spawn_linux_subreaper_detached
    argv = [sys.executable, "-c", "pass"]
    proc, control, cleanup, outcome, *_ = spawn(argv, tmp_path, dict(os.environ), **_wrapper_options())
    try:
        assert outcome == "ok"
        assert isinstance(proc.args, list) and proc.args[:4] == [sys.executable, "-I", "-B", "-c"]
    finally:
        confirmed = subreaper.stop_linux_subreaper_process(proc, control, cleanup_r=cleanup)
        proc.wait(timeout=5)
    assert confirmed is True
    with pytest.raises(TimeoutError, match="detached spawn timed out"):
        spawn(argv, tmp_path, dict(os.environ), **_wrapper_options(-1))
