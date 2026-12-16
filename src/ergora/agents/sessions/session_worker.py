"""Execute a reserved native turn and settle the original session packet."""

import hashlib
import os
import signal
import sys
from contextlib import suppress
from pathlib import Path
from threading import Thread
from typing import cast

import ergora.agents.attempts.invocation as agents
import ergora.evidence.agent_sources as agent_sources
import ergora.improvement.document_corrections as document_corrections
from ergora.agents.attempts import run_records
from ergora.agents.sessions import session_records
from ergora.agents.sessions.recipient_gate import RecipientBlocked, RecipientGate
from ergora.runtime import budget_clock
from ergora.runtime.process import process_identity, processes
from ergora.storage.assets import is_link
from ergora.storage.state import State


def session_main():
    """One explicit ordinary turn. Only this process owns native descendants."""
    home, ident, inherited = sys.argv[1:]
    state = State(Path(home))
    fd = int(inherited)
    document = agent_sources.find_run(state, agent_sources.packet(agent_sources.turn_folder(state, ident), 'request.json')['project'], ident)
    if document is None:
        raise ValueError('Session turn has no original reservation')
    root = document['session']['id']
    lock_path = state.root / 'runs' / (root + '.session.lock')
    if (os.fstat(fd).st_dev, os.fstat(fd).st_ino) != (lock_path.stat().st_dev, lock_path.stat().st_ino):
        raise ValueError('Session turn lacks its original inherited lifecycle lock')
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    folder = agent_sources.turn_folder(state, ident)
    request = agent_sources.packet(folder, 'request.json')
    if (agent_sources.sha(request) != document['request_sha256']
            or agent_sources.packet(folder / 'attempt')['request_sha256'] != document['request_sha256']):
        raise ValueError('Session effect differs from its consumed attempt')
    owner = process_identity.identity(os.getpid())
    stopping = False
    expired = False
    gate = None
    campaign_blocker = None
    observed_stop = False
    start_writer = None
    start_error = None

    def cancel(_signum, _frame):
        nonlocal stopping
        stopping = True
        processes.cancel_supervised()

    def should_stop():
        nonlocal expired
        nonlocal campaign_blocker
        nonlocal observed_stop
        if gate is not None:
            if observed_stop:
                return True
            if (folder / 'stop').exists():
                observed_stop = True
                return True
            try:
                campaign_blocker = gate.blocker()
            except (OSError, ValueError):
                campaign_blocker = 'authority_unavailable'
            if campaign_blocker is not None:
                observed_stop = True
                return True
        try:
            expired = budget_clock.remaining(request['clock'], request['timeout']) <= 0
        except ValueError:
            expired = True
        requested = stopping or expired or (folder / 'stop').exists()
        if gate is not None:
            observed_stop = requested
        return requested

    def publish_native_start(process):
        nonlocal start_writer, start_error
        binding = {'request_sha256': document['request_sha256'], 'owner': owner, 'process': process}

        def persist():
            nonlocal start_error
            try:
                run_records._publish_session_packet(folder / 'native-start', {'record.json': agent_sources.encode({
                    **binding, 'receipt_sha256': agent_sources.sha(binding)})})
            except (OSError, ValueError) as error:
                start_error = str(error)

        # The sole native reaper must keep polling even while storage stalls.
        try:
            start_writer = Thread(target=persist, daemon=True)
            start_writer.start()
        except RuntimeError as error:
            start_writer = None
            start_error = str(error)

    invocation_entered = False
    escaping = None
    document['execution_stopped'] = False
    try:
        run_records._publish_session_packet(folder / 'owner', {'record.json': agent_sources.encode({
            'identity': owner, 'request_sha256': document['request_sha256']})})
        signal.signal(signal.SIGTERM, cancel)
        signal.signal(signal.SIGINT, cancel)
        context = session_records._read_session_context(state, document)
        session_records._validate_session_authority(state, context)
        recipient = request['submitted'].get('campaign_recipient')
        if recipient is not None:
            gate = RecipientGate.load(state.root, document['project'], recipient)
            gate.require_turn(state, ident, root, request['context_digest'], document['role'],
                              request['native_id'], request['submitted'])
        if should_stop():
            document.update(status='cancelled', error='Turn stopped or expired before native effect')
        else:
            environment = dict(os.environ, CODEX_HOME=context['native_home'])
            native = {'configuration': context['inference'], 'native_id': request['native_id']}
            remaining = budget_clock.remaining(request['clock'], request['timeout'])
            if gate is not None:
                remaining = min(remaining, gate.remaining())
            invocation_entered = True
            if 'active_fixed_check' in request['submitted']:
                from ergora.agents.checks import active_fixed_check as active
                document.update(active.run(state, document, request, context, environment, fd, max(.01, remaining),
                    should_stop=should_stop, check_authority=lambda: session_records._validate_session_authority(state, context, verify_executable=False),
                    publish=run_records._publish_session_packet))
            else:
                document.update(agents.invoke(context['binding'], context['role'], request['prompt'], Path(context['repo']),
                    state.root / 'runs' / ident, cast(int, max(.01, remaining)),
                    request['schema'], env=environment, supervised=True, lock_fd=fd, session=native, stop_requested=should_stop,
                    **({'launch_prefix': gate.command_prefix(ident, fd), 'payload_executable': gate.payload_identity(),
                        'record_lifecycle': True} if gate is not None else {}),
                    on_start=publish_native_start if request['session']['parent_run'] is not None else None))
        if expired or campaign_blocker == 'expired':
            document['status'] = 'timed_out'
        document['execution_stopped'] = True
    except RecipientBlocked as error:
        outcome = 'timed_out' if str(error) in ('expired', 'native_turn_expired') else 'cancelled'
        document.update(status=outcome, error=str(error), execution_stopped=True)
    except (OSError, ValueError, TypeError, KeyError) as error:
        document.update(status='unknown' if invocation_entered else 'failed', error=str(error),
                        execution_stopped=not invocation_entered)
    except BaseException as error:
        escaping = error
        document.update(status='unknown' if invocation_entered else 'failed', error=f'{type(error).__name__}: {error}',
                        execution_stopped=not invocation_entered)
    try:
        if start_writer is not None:
            while start_writer.is_alive() and not should_stop():
                start_writer.join(timeout=.2)
            if start_writer.is_alive():
                start_error = 'Original native start receipt publication remained pending at stop or deadline'
        if start_error is None and document.get('payload_exec', {}).get('status') == 'unverified':
            start_error = 'Selected native payload exec was not verified'
        if campaign_blocker is not None:
            document['campaign_recipient_blocker'] = campaign_blocker
        if start_error is not None:
            document['native_start_error'] = start_error
        if document['execution_stopped']:
            try:
                # The native owner has returned from its only reaper. Persist only our
                # own closed artifacts; this is not a claim about provider-internal DBs.
                for output in (state.root / 'runs' / ident, state.root / 'runs' / (ident + '.protocol')):
                    if not output.exists():
                        continue
                    for path in output.iterdir():
                        if is_link(path) or not path.is_file():
                            raise ValueError('Native output archive contains a non-ordinary file')
                        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                        try:
                            agent_sources.sync_descriptor(descriptor)
                        finally:
                            os.close(descriptor)
                    agent_sources.sync_directory_chain(output)
                if document.get('result_sha256') is not None:
                    name = 'result.json' if request['schema'] is not None else 'result.txt'
                    if hashlib.sha256(agent_sources.artifact(state.root / 'runs' / ident, name, 8_388_608)).hexdigest() != document['result_sha256']:
                        raise ValueError('Durable result readback differs from the original result')
            except (OSError, ValueError) as error:
                document.update(status='unknown', error='Native artifacts lack durable confirmation: ' + str(error))
    except BaseException as error:
        if escaping is None:
            escaping = error
            document.update(status='unknown', error=f'{type(error).__name__}: {error}')
        else:
            escaping.add_note(f'Could not confirm original session evidence: {type(error).__name__}: {error}')
    run_records._store_session_final(state, folder, document, escaping)
    if escaping is not None:
        raise escaping
    correction = request.get('correction_suggestion', {})
    if (correction.get('available') and correction.get('proposal_id')
            and document['status'] == 'succeeded' and document['execution_stopped'] is True):
        # Original native final/result remain authoritative. A missing
        # learning completion is only observed as unavailable/unknown.
        with suppress(OSError, ValueError, KeyError, TypeError):
            document_corrections.complete_native(state, document['project'], correction['proposal_id'], ident,
                remaining=lambda: -1 if should_stop() else budget_clock.remaining(request['clock'], request['timeout']))
