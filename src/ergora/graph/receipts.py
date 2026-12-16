"""Owned local filesystem persistence and immutable dispatch record store for Campaigns."""

import errno
import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any

from ergora.definitions.bundles import parse_json
from ergora.graph.acceptance_projection import claim_record_name, validate_claim_command
from ergora.graph.decision_receipts import acceptance_record_name, validate_acceptance_command
from ergora.graph.frozen_plan import (
    check_record_name,
    validate_check_command,
    validate_plan,
    validate_rollover_command,
)
from ergora.graph.receipt_fields import (
    ACCEPTANCE_UPDATE_PREFIX,
    CLAIM_UPDATE_PREFIX,
    EXTERNAL_NOTICE_RECORD,
    MAX_PLAN_BYTES,
    MAX_RECORD_BYTES,
    SCREEN_OWNER_NOTICE_RECORD,
    WORKFLOW_TYPE,
    acceptance_contracts_by_id,
    assignment_task,
    attempt_document,
    external_notice_scope,
    recipient_task,
    require_screen_owner_notice,
    require_stop_receipt,
    result_document,
    rollover_task,
    safe_id,
    sha256,
    stop_intent,
    tasks_by_id,
    training_assignment_task,
    uuid_text,
    validate_stop_attempt,
    worker_queue,
    workflow_id,
)
from ergora.graph.wake_evidence import (
    require_assignment_bindings,
    require_recipient_binding,
    require_training_assignment_wait,
)
from ergora.storage.assets import canonical_sha256 as identity
from ergora.storage.assets import fsync_directory


def operator():
    if not hasattr(os, 'geteuid'):
        raise ValueError('Campaign operations require Unix effective UID and local owner permissions')
    return {'assurance': 'local-process-only', 'euid': os.geteuid()}


def _require_owned_stat(info: os.stat_result, path: Path, *, kind: str, private: bool = False) -> None:
    expected = stat.S_ISDIR if kind == 'directory' else stat.S_ISREG
    mask = 0o077 if private else 0o022
    if not expected(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & mask:
        raise ValueError(f'Campaign requires an owned {kind} with protected permissions: {path}')


def _owned(path: Path, *, kind: str, private: bool = False):
    _require_owned_stat(path.lstat(), path, kind=kind, private=private)


def _bytes(path: Path, size: int, *, owned_private: bool = False):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError('Campaign input and records require ordinary files') from error
        raise
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if owned_private:
            _require_owned_stat(info, path, kind='file', private=True)
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError('Campaign input and records require ordinary files')
        raw = stream.read(size + 1)
    if len(raw) > size:
        raise ValueError(f'Campaign file exceeds {size} bytes: {path.name}')
    return raw


def read_external_notice_payload(path):
    return _bytes(path, MAX_RECORD_BYTES)


def read_plan(path: Path, expected_sha: str):
    raw = _bytes(path, MAX_PLAN_BYTES)
    if hashlib.sha256(raw).hexdigest() != expected_sha:
        raise ValueError('Campaign plan file does not match --plan-sha256')
    plan = parse_json(raw.decode('utf-8'), 'campaign plan', finite=True, bounded=True)
    validate_plan(plan)
    return plan


def _sync_directory(path: Path):
    fsync_directory(path)


class CampaignFiles:
    def __init__(self, home: Path, project: str, campaign: str):
        if not safe_id(project) or not safe_id(campaign):
            raise ValueError('Campaign and project IDs require 1–64 letters, digits, underscores or hyphens')
        self.actor = operator()
        _owned(home, kind='directory')
        _owned(home / 'ergora.sqlite3', kind='file')
        self.home = home
        self.project = project
        self.campaign = campaign
        top = home / 'campaigns'
        self.directories = (top, top / project, top / project / campaign)
        self.directory = self.directories[-1]
        self.lock = self.directory / '.start.lock'

    def ensure_directory(self):
        for directory in self.directories:
            directory.mkdir(mode=0o700, exist_ok=True)
            _owned(directory, kind='directory', private=True)
            _sync_directory(directory.parent)
        try:
            descriptor = os.open(self.lock, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise ValueError(f'Campaign requires an owned file with protected permissions: {self.lock}') from error
            raise
        try:
            _require_owned_stat(os.fstat(descriptor), self.lock, kind='file', private=True)
        finally:
            os.close(descriptor)
        _sync_directory(self.directory)

    def _read(self, name):
        path = self.directory / f'{name}.json'
        try:
            raw = _bytes(path, MAX_RECORD_BYTES, owned_private=True)
        except FileNotFoundError:
            return None
        try:
            value = parse_json(raw.decode('utf-8'), path.name, finite=True, bounded=True)
        except RecursionError as error:
            raise ValueError(f'Campaign {name} exceeds the JSON nesting limit') from error
        if not isinstance(value, dict):
            raise ValueError(f'Campaign {name} is not a JSON object')
        return value

    def write(self, name, value, *, before_publish=None):
        raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
        if len(raw) > MAX_RECORD_BYTES:
            raise ValueError('Campaign dispatch record exceeds its byte limit')
        descriptor, temporary = tempfile.mkstemp(dir=self.directory, prefix='.pending-')
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if before_publish is not None:
                before_publish()
            os.link(temporary, self.directory / f'{name}.json')
        finally:
            Path(temporary).unlink(missing_ok=True)
        _sync_directory(self.directory)

    def load(self):
        for directory in self.directories:
            try:
                _owned(directory, kind='directory', private=True)
            except FileNotFoundError:
                return None, None, None
        opening = self._read('start-intent')
        # Read completion before attempt so later publications can only make the snapshot incomplete.
        result = self._read('start-result')
        attempt = self._read('start-attempt')
        if opening is None and (attempt is not None or result is not None):
            opening = self._read('start-intent')
            if opening is None:
                raise ValueError('Campaign has dispatch evidence without its original intent')
        if opening is not None:
            self._validate_opening(opening)
        if attempt is not None and (not uuid_text(attempt.get('attempt_id'))
                or identity(attempt) != identity(attempt_document(opening, attempt['attempt_id']))):
            raise ValueError('Campaign attempt differs from its original intent')
        if result is not None and (attempt is None or not uuid_text(result.get('run_id'))
                or identity(result) != identity(result_document(opening, attempt, result['run_id']))):
            raise ValueError('Campaign result differs from its original intent or attempt')
        return opening, attempt, result

    def require_screen_owner_notice(self, opening, run_id, task, notice):
        require_screen_owner_notice(opening, run_id, task, notice)
        if self._read(SCREEN_OWNER_NOTICE_RECORD) != notice:
            raise ValueError('Campaign screen notice differs from its saved original attempt')

    def load_external_notice(self, opening, run_id, task):
        record = self._read(EXTERNAL_NOTICE_RECORD)
        if record is None:
            return None
        scope = external_notice_scope(opening, run_id, task)
        if (record.keys() != {*scope, 'delivery_id', 'body_sha256', 'received_at_ns'}
                or any(record[key] != value for key, value in scope.items())
                or not uuid_text(record['delivery_id']) or not sha256(record['body_sha256'])
                or type(record['received_at_ns']) is not int
                or not 0 < record['received_at_ns'] < task['readback']['due_at'] * 10**9):
            raise ValueError('Campaign external notice differs from its saved original scope')
        return record

    def load_stop(self, opening, start_attempt, start_result):
        intent = self._read('stop-intent')
        result = self._read('stop-result')
        attempt = self._read('stop-attempt')
        if intent is None and (attempt is not None or result is not None):
            intent = self._read('stop-intent')
            if intent is None:
                raise ValueError('Campaign stop evidence lacks its original intent')
        if intent is None:
            return None, None, None
        run_id = intent.get('run_id')
        if (opening is None or start_attempt is None or not uuid_text(run_id)
                or (start_result is not None and start_result['run_id'] != run_id and rollover_task(opening) is None)
                or identity(intent) != identity(stop_intent(opening, identity(start_attempt), run_id))):
            raise ValueError('Campaign stop intent differs from the original start or first Run')
        if attempt is not None:
            validate_stop_attempt(intent, attempt)
        if result is not None:
            if attempt is None or result.keys() != {'receipt'}:
                raise ValueError('Campaign stop result lacks its original attempt or receipt')
            require_stop_receipt(intent, attempt, result['receipt'])
        return intent, attempt, result

    def load_check(self, opening, start_attempt, run_id, task, *, waiting=False):
        command = self._read(check_record_name(task['task_id'], waiting=waiting))
        if command is not None:
            if run_id is None:
                intent = command.get('intent')
                run_id = intent.get('run_id') if isinstance(intent, dict) else None
                if not uuid_text(run_id):
                    raise ValueError('Saved original check attempt has no valid first Run ID')
            validate_check_command(opening, identity(start_attempt), run_id, command)
            if (command['intent']['task_id'] != task['task_id']
                    or (command['intent']['operation'] == 'wait_check') != waiting):
                raise ValueError('Saved original check attempt names another campaign task or stage')
        return command

    def load_checks(self, opening, start_attempt, run_id):
        """Read saved attempts locally. The online owner verifies any successor authority."""
        commands = []
        update_ids = set()
        for task in tasks_by_id(opening).values():
            stages = (False, True) if task['source'].get('pending') is True else (False,)
            for waiting in stages:
                selected_run = run_id if waiting or rollover_task(opening) is None else None
                command = self.load_check(opening, start_attempt, selected_run, task, waiting=waiting)
                if command is None:
                    continue
                update_id = command['attempt']['update_id']
                if update_id in update_ids:
                    raise ValueError('Saved campaign task attempts share an original Update ID')
                update_ids.add(update_id)
                if run_id is None or rollover_task(opening) is None:
                    run_id = command['intent']['run_id']
                commands.append(command)
        return run_id, commands

    def load_rollover(self, opening, start_attempt, first_run_id):
        command = self._read('rollover-command')
        if command is not None:
            validate_rollover_command(opening, identity(start_attempt), first_run_id, command)
        return command

    def load_acceptance(self, opening, start_attempt, run_id, command_id: str) -> dict[str, Any] | None:
        if not safe_id(command_id):
            raise ValueError('Campaign acceptance command_id requires a safe identifier')
        command = self._read(acceptance_record_name(command_id))
        if command is not None:
            if run_id is None:
                intent = command.get('intent')
                run_id = intent.get('run_id') if isinstance(intent, dict) else None
                if not uuid_text(run_id):
                    raise ValueError('Saved original acceptance attempt has no valid Run ID')
            if not isinstance(run_id, str):
                raise ValueError('Saved original acceptance attempt has no valid Run ID')
            validate_acceptance_command(opening, identity(start_attempt), run_id, command)
            if command['attempt']['update_id'] != ACCEPTANCE_UPDATE_PREFIX + command_id:
                raise ValueError('Saved original acceptance attempt names another command_id')
        return command

    def load_acceptances(self, opening, start_attempt, run_id) -> tuple[str | None, list[dict[str, Any]]]:
        """Read saved local acceptance attempts deterministically without claiming remote admission."""
        if not acceptance_contracts_by_id(opening) or not self.directory.is_dir():
            return run_id, []
        commands: list[dict[str, Any]] = []
        update_ids: set[str] = set()
        for path in sorted(self.directory.glob('acceptance-*.json')):
            command_id = path.stem.removeprefix('acceptance-')
            command = self.load_acceptance(opening, start_attempt, run_id, command_id)
            if command is None:
                continue
            update_id = command['attempt']['update_id']
            if update_id in update_ids:
                raise ValueError('Saved campaign acceptance attempts share an original Update ID')
            update_ids.add(update_id)
            if run_id is None:
                run_id = command['intent']['run_id']
            commands.append(command)
        return run_id, commands

    def load_claim(self, opening, start_attempt, run_id, command_id: str) -> dict[str, Any] | None:
        if not safe_id(command_id):
            raise ValueError('Campaign claim command_id requires a safe identifier')
        command = self._read(claim_record_name(command_id))
        if command is not None:
            if run_id is None:
                intent = command.get('intent')
                run_id = intent.get('run_id') if isinstance(intent, dict) else None
                if not uuid_text(run_id):
                    raise ValueError('Saved original claim attempt has no valid Run ID')
            if not isinstance(run_id, str):
                raise ValueError('Saved original claim attempt has no valid Run ID')
            validate_claim_command(opening, identity(start_attempt), run_id, command)
            if command['attempt']['update_id'] != CLAIM_UPDATE_PREFIX + command_id:
                raise ValueError('Saved original claim attempt names another command_id')
        return command

    def load_claims(self, opening, start_attempt, run_id) -> tuple[str | None, list[dict[str, Any]]]:
        """Read saved local successor claim attempts deterministically without claiming remote admission."""
        if not acceptance_contracts_by_id(opening) or not self.directory.is_dir():
            return run_id, []
        commands: list[dict[str, Any]] = []
        update_ids: set[str] = set()
        for path in sorted(self.directory.glob('claim-*.json')):
            command_id = path.stem.removeprefix('claim-')
            command = self.load_claim(opening, start_attempt, run_id, command_id)
            if command is None:
                continue
            update_id = command['attempt']['update_id']
            if update_id in update_ids:
                raise ValueError('Saved campaign claim attempts share an original Update ID')
            update_ids.add(update_id)
            if run_id is None:
                run_id = command['intent']['run_id']
            commands.append(command)
        return run_id, commands

    def _validate_opening(self, opening):
        fields = {'schema_version', 'mode', 'control_home', 'project', 'project_revision', 'registration',
                  'configuration_sha256', 'campaign', 'actor', 'scheduler', 'creation_id', 'plan', 'plan_sha256',
                  'plan_document_sha256', 'task_queue', 'workflow_id', 'workflow_type'}
        if (set(opening) - {'recipient_binding', 'assignment_binding', 'training_wait'} != fields
                or type(opening['schema_version']) is not int or opening['schema_version'] != 1
                or opening['control_home'] != str(self.home)
                or opening['project'] != self.project or opening['campaign'] != self.campaign
                or identity(opening['actor']) != identity(self.actor)
                or type(opening['project_revision']) is not int or opening['project_revision'] < 1
                or not uuid_text(opening['creation_id']) or not sha256(opening['plan_sha256'])
                or not sha256(opening['configuration_sha256'])
                or opening['workflow_type'] != WORKFLOW_TYPE
                or opening['workflow_id'] != workflow_id(self.project, self.campaign)):
            raise ValueError('Campaign intent differs from its original project, control home or operator')
        validate_plan(opening['plan'])
        self._validate_recipient_bindings(opening)
        if opening['plan_document_sha256'] != identity(opening['plan']):
            raise ValueError('Campaign intent does not bind its saved plan document')
        scheduler = opening['scheduler']
        if (not isinstance(scheduler, dict) or set(scheduler) != {'tool', 'address', 'namespace', 'task_queue'}
                or scheduler['tool'] != 'temporal'
                or any(not isinstance(value, str) or not value.strip() for value in scheduler.values())
                or opening['task_queue'] != worker_queue(self.project, self.campaign, scheduler, opening['creation_id'])):
            raise ValueError('Campaign intent differs from its original scheduler or dedicated queue')
        registration = opening['registration']
        if (not isinstance(registration, dict) or set(registration) != {'sha256', 'operation_id', 'intent_sha256'}
                or not sha256(registration['sha256']) or not sha256(registration['intent_sha256'])
                or not isinstance(registration['operation_id'], str)
                or re.fullmatch('[0-9a-f]{32}', registration['operation_id']) is None):
            raise ValueError('Campaign intent lacks its original published registration identity')
        if training_assignment_task(opening) is not None:
            require_training_assignment_wait(opening, opening.get('training_wait'))
        elif 'training_wait' in opening:
            raise ValueError('Campaign intent cannot carry an unselected managed training assignment wait')

    @staticmethod
    def _validate_recipient_bindings(opening):
        recipient = recipient_task(opening)
        if recipient is None:
            if opening['mode'] != 'record_only' or 'recipient_binding' in opening:
                raise ValueError('Record-only Campaign cannot contain recipient execution authority')
        else:
            if opening['mode'] != 'codex_recipient':
                raise ValueError('Campaign opening does not authorize its frozen Codex recipient')
            require_recipient_binding(opening.get('recipient_binding'))
        if assignment_task(opening) is not None:
            role = opening['plan']['assignment']['assignee']['role']
            require_assignment_bindings(opening['recipient_binding'], opening.get('assignment_binding'), role)
        elif 'assignment_binding' in opening:
            raise ValueError('Campaign lacks an original assignment for the frozen independent recipient')
