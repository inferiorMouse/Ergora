from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from ergora.execution.registered import (
    STATE,
    candidate_check_gate,
    environment,
    git,
    read,
    require,
    write,
)


def child_environment() -> dict[str, str]:
    source = environment()
    names = {
        'PATH',
        'HOME',
        'USER',
        'LOGNAME',
        'SHELL',
        'LANG',
        'TZ',
        'TMPDIR',
        'TERM',
        'HTTP_PROXY',
        'HTTPS_PROXY',
        'ALL_PROXY',
        'NO_PROXY',
        'http_proxy',
        'https_proxy',
        'all_proxy',
        'no_proxy',
    }
    names.update(
        {
            'CUDA_VISIBLE_DEVICES',
            'NVIDIA_VISIBLE_DEVICES',
            'LD_LIBRARY_PATH',
            'OMP_NUM_THREADS',
        }
    )
    names.update(k for k in source if k.startswith(('NCCL_', 'TORCH_')))
    env = {k: v for k, v in source.items() if k in names or k.startswith('LC_')}
    env.update(PYTHONDONTWRITEBYTECODE='1', DO_NOT_TRACK='1')
    return env


def mapped_command(request: dict) -> list[str]:
    output = request['output']
    return [output + item[4:] if item == '/out' or item.startswith('/out/') else item for item in request['command']]


def snapshot(checkout: Path) -> tuple[str, str, str]:
    content = hashlib.sha256(git(checkout, 'diff', '--binary', 'HEAD', '--').stdout.encode())
    for relative in git(checkout, 'ls-files', '--others', '--exclude-standard', '-z').stdout.split('\0'):
        if not relative:
            continue
        path = checkout / relative
        content.update(relative.encode())
        if path.is_symlink():
            content.update(os.readlink(path).encode())
        else:
            with path.open('rb') as stream:
                content.update(hashlib.file_digest(stream, 'sha256').digest())
    return (
        git(checkout, 'rev-parse', 'HEAD').stdout.strip(),
        git(checkout, 'status', '--porcelain=v1', '-z', '--untracked-files=all').stdout,
        content.hexdigest(),
    )


def stop(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)


def run(folder: Path) -> None:
    require(folder.resolve().is_relative_to((STATE / 'processes').resolve()), 'Job is outside the process registry')
    with (folder / 'lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if (folder / 'terminal.json').exists():
            return
        request = read(folder / 'request.json')
        # A lost monitor is an observation gap, not a new process outcome.
        # Leave the original started record and missing terminal intact.
        require(
            not (folder / 'started.json').exists(),
            'Previous process submission has an unknown outcome. No automatic re-execution; reconcile its recorded PID and output.',
        )
        binding = (
            {
                'binding': request['binding'],
                'request_sha256': hashlib.sha256(
                    json.dumps(
                        request, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False
                    ).encode('utf-8')
                ).hexdigest(),
            }
            if 'binding' in request
            else {}
        )
        output = Path(request['output'])
        output.mkdir(parents=True, exist_ok=True, mode=0o700)
        code = 125
        detail = ''
        process = None
        started = time.time()
        log_path = output / 'execution.log'
        try:
            from ergora.execution.sandbox import process_deadline

            require(
                folder.name == request['name'] and re.fullmatch(r'af-oracle-[a-f0-9]{64}-[a-f0-9]{64}', folder.name)
                and isinstance(request.get('binding'), dict)
                and not any(request.get(key) is not None for key in ('model', 'protocol', 'policy')),
                'Only bound fixed-check process requests can be executed',
            )
            cutoff = process_deadline(request.get('deadline'), request['binding'])
            if cutoff is None:
                raise RuntimeError("Process monitor requires a valid deadline cutoff")
            fence = Path(request['fence']) if request['fence'] else None
            require(fence is None or not fence.exists(), 'Cancelled before process start')
            checkout = Path(request['checkout'])
            before = snapshot(checkout) if not request['writable'] else None
            require(
                time.monotonic() < cutoff,
                'Original process deadline expired during checkout snapshot',
            )
            command = mapped_command(request)
            write(
                folder / 'started.json',
                {'time': started, 'name': request['name'], 'command': command, 'monitor_pid': os.getpid(), **binding},
            )
            with log_path.open('ab') as log:
                child_env = child_environment()
                scoped = fence is not None and fence.parent == STATE / 'fences/fixed-candidate-check'
                with candidate_check_gate(fence) if scoped else contextlib.nullcontext():
                    require(fence is None or not fence.exists(), 'Cancelled at original last process admission')
                    cutoff = process_deadline(request['deadline'], request['binding'])
                    if cutoff is None:
                        raise RuntimeError("Process monitor requires a valid deadline cutoff at admission")
                    remaining = min(request['timeout'], cutoff - time.monotonic())
                    require(remaining > 0, 'Original process deadline expired at last process admission')
                    process = subprocess.Popen(
                        ['/usr/bin/timeout', '--signal=TERM', '--kill-after=5', str(remaining), *command],
                        cwd=checkout,
                        stdin=subprocess.DEVNULL,
                        stdout=log,
                        stderr=log,
                        env=child_env,
                        start_new_session=True,
                        pass_fds=(lock.fileno(),),
                    )
                stat = Path(f'/proc/{process.pid}/stat').read_text().rsplit(')', 1)[1].split()
                write(
                    folder / 'pid.json',
                    {
                        'pid': process.pid,
                        'start_ticks': stat[19],
                        'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                    },
                )
                deadline = min(cutoff, time.monotonic() + remaining)
                while process.poll() is None:
                    if (fence and fence.exists()) or time.monotonic() >= deadline:
                        detail = (
                            'Cancellation fence observed' if fence and fence.exists() else 'Process walltime exceeded'
                        )
                        stop(process)
                        break
                    time.sleep(min(0.2, max(0, deadline - time.monotonic())))
                code = process.wait()
            if before is not None and snapshot(checkout) != before:
                code = 126
                detail = 'A stage declared read-only changed the checkout or HEAD; inspect its diff'
        except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as error:
            if process is not None and process.poll() is None:
                stop(process)
            detail = f'{type(error).__name__}: {error}'
            code = 125
        with log_path.open('a') as log:
            log.write('\n' + json.dumps({'returncode': code, 'detail': detail}) + '\n')
        write(
            folder / 'terminal.json',
            {
                'name': request['name'],
                'returncode': code,
                'detail': detail,
                'started_at': started,
                'finished_at': time.time(),
                **binding,
            },
        )


if __name__ == '__main__':
    require(len(sys.argv) == 2, 'Expected a process registry directory')
    run(Path(sys.argv[1]))
