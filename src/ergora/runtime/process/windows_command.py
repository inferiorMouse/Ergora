"""Assign the waiting Windows child to its Job before releasing command input."""

import json
import os
import subprocess
import sys
import time

from ergora.runtime.process import process_streams


def _run_windows(argv, cwd, output, timeout, stdin, env, deadline=None, stop_requested=None, *,
                 inactivity_timeout=None, stream_observer=None, poll_progress=None):
    from ergora.runtime.process.windows_job import Job

    environment = dict(os.environ if env is None else env, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    request = json.dumps({"argv": argv, "stdin": stdin, "deadline_monotonic": deadline}, ensure_ascii=False)
    status = "succeeded"
    inactivity_expired = False
    with (output / "stdout.txt").open("w", encoding="utf-8") as stdout, (output / "stderr.txt").open("w", encoding="utf-8") as stderr:
        tailer = process_streams._open_tailer(output, stdout, stderr, stream_observer)
        try:
            with Job() as job:
                if stop_requested is not None and stop_requested():
                    return {"status": "cancelled", "returncode": None, "output": str(output)}
                if deadline is not None and time.monotonic() >= deadline:
                    return {"status": "timed_out", "returncode": None, "output": str(output)}
                process = subprocess.Popen([sys.executable, "-m", "ergora.runtime.process.windows_command", "--windows-child"],
                                           cwd=cwd, env=environment, stdin=subprocess.PIPE, stdout=stdout,
                                           stderr=stderr, text=True, encoding="utf-8",
                                           creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
                try:
                    # Our child waits for stdin. No user program runs before assignment.
                    job.assign(process.pid)
                    if tailer is not None:
                        process_streams._notify_observer(stream_observer, "on_launch")
                    wait_deadline = process_streams._wait_deadline(timeout, deadline)
                    activity = (None if inactivity_timeout is None
                                else process_streams._InactivityClock(inactivity_timeout, stdout, stderr))
                    poll_step = 0.05 if tailer is not None else 0.2
                    payload = request
                    while True:
                        idle_remaining = process_streams._poll_activity(tailer, activity, poll_progress)
                        if stop_requested is not None and stop_requested():
                            status = "cancelled"
                            break
                        interval = poll_step if wait_deadline is None else min(poll_step, wait_deadline - time.monotonic())
                        if interval <= 0:
                            status = "timed_out"
                            break
                        if idle_remaining is not None:
                            if idle_remaining <= 0:
                                status, inactivity_expired = "timed_out", True
                                break
                            interval = min(interval, idle_remaining)
                        try:
                            # Windows native waits can defer Python signal handlers.
                            # Return to Python regularly so Ctrl+C can close the job.
                            process.communicate(payload, timeout=interval)
                            if stop_requested is not None and stop_requested():
                                status = "cancelled"
                            elif ((deadline is not None or activity is not None)
                                  and wait_deadline is not None and time.monotonic() >= wait_deadline):
                                status = "timed_out"
                            break
                        except subprocess.TimeoutExpired:
                            payload = None  # communicate must receive stdin only once.
                        except KeyboardInterrupt:
                            status = "cancelled"
                            break
                except BaseException:
                    process.kill()  # Also covers assignment failure before the gate opens.
                    process.wait()
                    raise
            process.communicate()  # The entire job has stopped, including inherited descendants.
            if tailer is not None:
                tailer.drain()
                process_streams._notify_observer(stream_observer, "on_exit")
        finally:
            if tailer is not None:
                tailer.close()
    if process.returncode and status == "succeeded":
        status = "failed"
    result = {"status": status, "returncode": process.returncode, "output": str(output)}
    if inactivity_expired:
        result["timeout_reason"] = "inactivity"
    return result


if __name__ == "__main__":
    if os.name != "nt" or sys.argv[1:] != ["--windows-child"]:
        raise SystemExit("This entry point is the internal process command gate")
    request = json.load(sys.stdin)
    # Binary input preserves the prompt's exact UTF-8 bytes, including mixed LF/CRLF.
    payload = request["stdin"].encode("utf-8")
    deadline = request["deadline_monotonic"]
    if deadline is not None and time.monotonic() >= deadline:
        raise SystemExit("Windows command deadline expired before admission")
    raise SystemExit(subprocess.run(request["argv"], input=payload).returncode)
