"""Authenticate an original signed GitHub workflow notice for a selected Campaign task."""

import hashlib
import hmac
import os
import re

from ergora.storage.assets import parse_json


def validate_source(source):
    fields = {'secret_env', 'repository', 'workflow_path', 'run_id', 'run_attempt', 'head_sha'}
    if (not isinstance(source, dict) or source.keys() != fields
            or not all(isinstance(source[key], str)
                       for key in ('secret_env', 'repository', 'workflow_path', 'head_sha'))
            or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', source['secret_env'])
            or not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}', source['repository'])
            or not re.fullmatch(r'\.github/workflows/[A-Za-z0-9._-]{1,120}\.ya?ml', source['workflow_path'])
            or not re.fullmatch('[0-9a-f]{40}', source['head_sha'])
            or not all(type(source[key]) is int and source[key] > 0 for key in ('run_id', 'run_attempt'))):
        raise ValueError('GitHub Actions notice requires a secret reference and the exact original workflow run')


def verify_signature(source, raw, signature):
    """Verify the exact request bytes before decoding any event fields."""
    secret = os.environ.get(source['secret_env'])
    if not secret:
        raise ValueError('GitHub Actions notice secret is unavailable')
    expected = 'sha256=' + hmac.new(secret.encode('utf-8'), raw, hashlib.sha256).hexdigest()
    if (not isinstance(signature, str) or not re.fullmatch(r'sha256=[0-9a-f]{64}', signature)
            or not hmac.compare_digest(signature, expected)):
        raise ValueError('GitHub Actions notice signature is invalid')
    return hashlib.sha256(raw).hexdigest()


def verify_event(source, event):
    """Match a completed workflow event against the original selected attempt."""
    if not isinstance(event, dict):
        raise ValueError('GitHub Actions notice requires an original workflow_run event')
    repository, workflow, run = (event.get(key) for key in ('repository', 'workflow', 'workflow_run'))
    if (event.get('action') != 'completed'
            or not isinstance(repository, dict) or not isinstance(workflow, dict) or not isinstance(run, dict)
            or repository.get('full_name') != source['repository'] or workflow.get('path') != source['workflow_path']
            or type(run.get('id')) is not int or run['id'] != source['run_id']
            or type(run.get('run_attempt')) is not int or run['run_attempt'] != source['run_attempt']
            or run.get('head_sha') != source['head_sha'] or run.get('status') != 'completed'
            or run.get('conclusion') != 'success'):
        raise ValueError('GitHub Actions notice differs from the selected successful original workflow run')


def authenticate(source, raw, signature):
    digest = verify_signature(source, raw, signature)
    event = parse_json(raw.decode('utf-8'), 'GitHub Actions notice', finite=True, bounded=True)
    verify_event(source, event)
    return digest
