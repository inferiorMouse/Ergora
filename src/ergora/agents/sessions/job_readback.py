"""Own one independently guarded native read for a frozen Campaign task."""

import asyncio
import os
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from temporalio import activity
from temporalio.exceptions import ApplicationError

from ergora.agents.checks import action_observations, check_operations
from ergora.graph.frozen_plan import check_receipt
from ergora.graph.receipt_fields import (
    FIXED_CHECK_RECOVERY_ACTIVITY,
    READBACK_ACTIVITY,
    READBACK_CLEANUP_SECONDS,
    readback_task,
    require_check_project,
    training_readback_task,
    verify_registration,
)
from ergora.graph.receipts import CampaignFiles
from ergora.graph.wake_evidence import (
    readback_grant,
    readback_id,
    receipt_recovery_activity,
    receipt_recovery_id,
)
from ergora.runtime.process import process_identity
from ergora.storage.assets import canonical_sha256 as identity
from ergora.storage.state import State, file_lock


class CampaignReadback:
    def __init__(self, files, opening, start_attempt, run_id):
        self.files = files
        self.opening = opening
        self.start_attempt = start_attempt
        self.run_id = run_id

    @activity.defn(name=FIXED_CHECK_RECOVERY_ACTIVITY)
    async def recover_fixed_check(self, grant: dict) -> dict:
        from ergora.agents.sessions.recipient_gate import verified_receipt_recovery

        info = activity.info()
        task = readback_task(self.opening)
        recovery = receipt_recovery_activity(task)
        waiting = self.files.load_check(self.opening, self.start_attempt, self.run_id, task, waiting=True)
        if (recovery != FIXED_CHECK_RECOVERY_ACTIVITY or info.activity_type != recovery or info.attempt != 1
                or info.workflow_id != self.opening['workflow_id'] or info.workflow_run_id != self.run_id
                or info.activity_id != receipt_recovery_id(grant) or waiting is None
                or grant != readback_grant(self.opening, self.run_id, task, check_receipt(waiting))):
            raise ValueError('Campaign recovery requires its selected original read')

        def require_open(work_cutoff=None):
            opening, start, result = self.files.load()
            if opening != self.opening or start != self.start_attempt or result is None or result['run_id'] != self.run_id:
                raise ValueError('Campaign original start changed before receipt recovery')
            stop, _, _ = self.files.load_stop(opening, start, result)
            wall = time.time()
            if (stop is not None or self.files._read('readback-cancel') is not None
                    or wall < grant['due_at'] or wall >= grant['deadline_at'] - READBACK_CLEANUP_SECONDS
                    or (work_cutoff is not None and time.monotonic() >= work_cutoff)):
                raise ValueError('Campaign receipt recovery no longer admits the original receipt')

        require_open()
        require_check_project(State(self.files.home, read_only=True), self.opening)
        _, reply, guard, model = verified_receipt_recovery(self.files, self.opening, self.start_attempt, self.run_id, task)
        _require_original_read_exits(guard, model)
        require_open(guard['work_cutoff_monotonic'])
        return reply

    def guard_command(self) -> list[str]:
        return [sys.executable, '-P', '-m', 'ergora.agents.sessions.job_readback', str(self.files.home),
                self.files.project, self.files.campaign]

    @activity.defn(name=READBACK_ACTIVITY)
    async def read(self, grant: dict) -> dict:
        info = activity.info()
        task = readback_task(self.opening)
        if training_readback_task(task):
            raise ApplicationError('Training readback is unavailable', non_retryable=True)
        waiting = self.files.load_check(self.opening, self.start_attempt, self.run_id, task, waiting=True)
        wall = time.time()
        if (info.attempt != 1 or info.workflow_id != self.opening['workflow_id'] or info.workflow_run_id != self.run_id
                or info.activity_type != READBACK_ACTIVITY or info.activity_id != readback_id(grant) or waiting is None
                or grant != readback_grant(self.opening, self.run_id, task, check_receipt(waiting))
                or wall < grant['due_at'] or wall >= grant['deadline_at'] - READBACK_CLEANUP_SECONDS):
            raise ApplicationError('Fixed-check readback does not bind the current original wait', non_retryable=True)
        self.files.write('readback-attempt', {'grant': grant, 'activity_id': info.activity_id,
                                               'worker': process_identity.identity(os.getpid())})
        spawning = asyncio.create_task(asyncio.create_subprocess_exec(
            *self.guard_command(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, start_new_session=True))
        waiter = None
        try:
            child = await asyncio.shield(spawning)
            waiter = asyncio.create_task(child.wait())
            while not waiter.done():
                activity.heartbeat(info.activity_id)
                await asyncio.wait((waiter,), timeout=.15)
        except asyncio.CancelledError:
            await self._cancel_guard(info.activity_id, spawning, waiter)
            raise
        result = self.files._read('readback-result')
        cleanup = self.files._read('readback-cleanup')
        if (child.returncode != 0 or result is None or result['activity_id'] != info.activity_id
                or cleanup is None or cleanup['activity_id'] != info.activity_id
                or result['reader_cleanup_sha256'] != identity(cleanup)):
            raise ApplicationError('Original fixed-check readback result is unavailable', non_retryable=True)
        return result

    async def _cancel_guard(self, activity_id, spawning, waiter):
        write_error = None
        try:
            self.files.write('readback-cancel', {'activity_id': activity_id})
        except OSError as error:
            write_error = error
        if waiter is None:
            async def wait_for_guard():
                guard = await spawning
                return await guard.wait()

            waiter = asyncio.create_task(wait_for_guard())
        # A failed record write or later cancellation cannot transfer guard ownership.
        try:
            while not waiter.done():
                try:
                    await asyncio.shield(waiter)
                except asyncio.CancelledError:
                    continue
            waiter.result()
        except (Exception, asyncio.CancelledError) as error:
            if write_error is not None:
                raise write_error from error
            raise
        if write_error is not None:
            raise write_error from None


def _require_original_read_exits(guard, model):
    boot = process_identity.identity(os.getpid())['boot_id']
    for role, saved in (('worker', guard['worker']), ('guard', guard['guard']), ('reader', model)):
        if (not isinstance(saved, dict) or saved.keys() != {'pid', 'start_ticks', 'boot_id'}
                or not isinstance(saved['start_ticks'], str)
                or not saved['start_ticks'].isdigit() or type(saved['pid']) is not int or saved['pid'] <= 0
                or saved['boot_id'] != boot):
            raise ValueError('Campaign receipt recovery cannot verify the original process identity')
        ticks = saved['start_ticks']
        if not ticks.isascii() or (ticks != '0' and ticks.startswith('0')):
            raise ValueError('Campaign receipt recovery cannot verify the original process identity')
        try:
            exited = False
            if role == 'worker':
                process_state, original_process = process_identity.observe_process(saved['pid'])
                exited = process_state in ('Z', 'X', 'x')
            else:
                original_process = process_identity.identity(saved['pid'])
        except FileNotFoundError:
            continue
        if original_process == saved and not exited:
            raise ValueError('Campaign receipt recovery requires the original processes to have exited')


def _guard_attempt(files):
    request = files._read('readback-attempt')
    if request is None:
        raise ValueError('Campaign guard requires an original read attempt')
    if 'owner_notice' in request:
        raise ValueError('A fixed-check readback cannot use a screen notice')
    grant, worker, activity_id = request['grant'], request['worker'], request['activity_id']
    if process_identity.identity(os.getppid()) != worker:
        raise ValueError('Original Campaign Worker is unavailable before guard admission')
    return grant, worker, activity_id


def _guard_task(files, grant, activity_id, opening, attempt):
    task = readback_task(opening)
    run_id = grant['run_id']
    if training_readback_task(task):
        raise ValueError('Training readback is unavailable')
    waiting = files.load_check(opening, attempt, run_id, task, waiting=True)
    if (waiting is None or grant != readback_grant(opening, run_id, task, check_receipt(waiting))
            or activity_id != readback_id(grant)):
        raise ValueError('Readback guard does not bind the original wait')
    return task


def _worker_available(worker):
    try:
        return process_identity.identity(worker['pid']) == worker
    except (OSError, ValueError):
        return False


def _guard(home, project, campaign):
    from ergora.configuration.registration_files import validate_installation

    state = State(Path(home), read_only=True)
    files = CampaignFiles(state.root, project, campaign)
    grant, worker, activity_id = _guard_attempt(files)
    sampled = time.monotonic()
    remaining = grant['deadline_at'] - time.time()
    deadline = sampled + remaining
    work_cutoff = deadline - READBACK_CLEANUP_SECONDS
    guard = process_identity.identity(os.getpid())
    opening, attempt, result = files.load()
    if result is not None and result['run_id'] != grant['run_id']:
        raise ValueError('Readback guard does not bind the original start')
    task = _guard_task(files, grant, activity_id, opening, attempt)
    fenced_publication = receipt_recovery_activity(task) == FIXED_CHECK_RECOVERY_ACTIVITY
    files.write('readback-guard', {'activity_id': activity_id, 'worker': worker, 'guard': guard,
                                   'deadline_monotonic': deadline, 'work_cutoff_monotonic': work_cutoff})
    verify_registration(state, opening)
    selected = require_check_project(state, opening)
    validate_installation(Path(selected['registration']['definition']['execution']['installation']))

    def stopped():
        if time.time() >= grant['deadline_at'] - READBACK_CLEANUP_SECONDS or not _worker_available(worker):
            return True
        cancel = files._read('readback-cancel')
        if cancel == {'activity_id': activity_id}:
            return True
        intent, _, stop = files.load_stop(opening, attempt, result)
        return intent is not None if fenced_publication else stop is not None and stop['receipt']['decision'] == 'accepted'

    def save_cleanup(receipt):
        files.write('readback-cleanup', {'activity_id': activity_id, 'receipt': receipt,
                                         'reaped_at_monotonic': time.monotonic()})

    if task is None:
        raise RuntimeError("Job readback requires an admitted task")
    source = task['source']
    check_operations.register_action_observers()
    action = action_observations.FixedCheckStatus(source['operation_id'], source['job_sha256'], verify_pending=True)
    status = action_observations.observe(action, selected, state.root, deadline=work_cutoff,
                                         stop_requested=stopped, supervised_cleanup=save_cleanup)
    cleanup = files._read('readback-cleanup')
    if (cleanup is None or cleanup['receipt']['owner'] != guard or not cleanup['receipt']['model_waited']
            or cleanup['receipt']['remaining_children'] or stopped()):
        raise ValueError('Original fixed-check reader cleanup is unavailable')
    observed = {'activity_id': activity_id, 'observation': status, 'reader_cleanup_sha256': identity(cleanup)}
    if fenced_publication:
        _publish_guarded_result(files, observed, work_cutoff, stopped)
    else:
        files.write('readback-result', observed)


def _publish_guarded_result(files, observed, work_cutoff, stopped):
    def require_window():
        if time.monotonic() >= work_cutoff:
            raise TimeoutError('Original Campaign readback result reached its publication cutoff')
        if stopped():
            raise ValueError('Original Campaign no longer admits the readback result')

    with ExitStack() as claim:
        while True:
            require_window()
            try:
                claim.enter_context(file_lock(files.lock, blocking=False))
            except BlockingIOError:
                time.sleep(min(.025, max(0, work_cutoff - time.monotonic())))
            else:
                break
        require_window()
        files.write('readback-result', observed, before_publish=require_window)


if __name__ == '__main__':
    try:
        _guard(*sys.argv[1:])
    except (KeyboardInterrupt, OSError, ValueError, TimeoutError, KeyError, TypeError) as error:
        raise SystemExit(str(error)) from error
