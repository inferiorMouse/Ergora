"""Issue protocols; each implementation owns its native identity and request paths."""

import hashlib
import json
import os
import re
from abc import ABC, abstractmethod
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request

from ergora.configuration import catalog as components
from ergora.configuration import validation as contracts
from ergora.issues import identity as issue_sources
from ergora.storage import urls
from ergora.storage.state import now

_RESPONSE_LIMIT = 1_048_576
_FULL_OID = r'(?:[0-9a-f]{40}|[0-9a-f]{64})'


class _HTTPStatusError(ValueError):
    def __init__(self, operation: str, status: int):
        self.status = status
        super().__init__(f'Tracker {operation} failed with HTTP {status}')


class IssueBackend(ABC):
    token_header: str

    def __init__(self, binding: dict):
        contracts.validate(binding, components.COMPONENTS[binding['tool']]['configuration'], 'Tracker binding')
        self.binding = dict(binding)
        self.api_url = issue_sources.tracker_identity(binding)['api_url']
        self._write_headers = None

    def diagnostics(self) -> dict:
        variable = self.binding.get('token_env')
        present = not variable or bool(os.environ.get(variable))
        return {'installed': True, 'authentication': 'not_required' if not variable else
                'credentials_present' if present else 'credentials_missing',
                'task_availability': 'not_checked' if present else 'blocked',
                'remediation': ['Use ergora ops github or ergora review collect for an explicit read; credential presence does not verify access or quota.']}

    @abstractmethod
    def path(self, issue_id: str) -> str:
        """Address a repository number or project iid, never a global issue ID."""

    def headers(self) -> dict:
        headers = {'Accept': 'application/json', 'User-Agent': 'Ergora-issue-reader'}
        variable = self.binding.get('token_env')
        if variable:
            token = os.environ.get(variable)
            if not token:
                raise ValueError('Missing tracker credential environment variable: ' + variable)
            if not all(33 <= ord(character) <= 126 for character in token):
                raise ValueError('Tracker credential must be a single printable ASCII header value: ' + variable)
            headers[self.token_header] = self.token_value(token)
        return headers

    def token_value(self, token: str) -> str:
        return token

    @abstractmethod
    def issue(self, document: dict) -> tuple[int, dict]:
        """Return the local issue number and a common, lossless-text observation."""

    @staticmethod
    def _identifier(issue_id: str) -> None:
        if not isinstance(issue_id, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', issue_id):
            raise ValueError('Issue ID must be a positive repository number or project iid')

    def _request(self, method: str, path: str, body: dict | None = None, *, authenticated: bool = False,
                 expected_status: int | None = None):
        headers = self.headers() if not authenticated else self._authenticated_headers()
        encoded = None if body is None else json.dumps(body, ensure_ascii=False, allow_nan=False).encode('utf-8')
        if encoded is not None:
            headers = {**headers, 'Content-Type': 'application/json'}
        url = path if path.startswith(('http://', 'https://')) else self.api_url + path
        request = Request(url, data=encoded, headers=headers, method=method)
        operation = 'read' if method == 'GET' else 'write'
        expected = expected_status if expected_status is not None else 200 if method == 'GET' else 201
        try:
            # A write is exactly one HTTP attempt: no redirect or automatic retry.
            with urls.open_http(request, timeout=20, policy=urls.parse_proxy_policy(self.binding)) as response:
                if response.status != expected:
                    raise ValueError(f'Tracker {operation} expected HTTP {expected}, received {response.status}')
                raw = response.read(_RESPONSE_LIMIT + 1)
                response_headers = response.headers
                remaining = response.length
        except HTTPError as error:
            error.close()
            raise _HTTPStatusError(operation, error.code) from None
        except (URLError, OSError, HTTPException) as error:
            raise ValueError(f'Tracker {operation} unavailable: ' + type(error).__name__) from None
        if len(raw) > _RESPONSE_LIMIT:
            raise ValueError('Complete tracker response exceeds 1 MiB')
        if remaining not in (None, 0):
            raise ValueError('Tracker response ended before its declared content length')
        return raw, response_headers

    def _document(self, path: str, *, optional: bool = False) -> tuple[dict | None, dict]:
        try:
            raw, _ = self._request('GET', path)
        except _HTTPStatusError as error:
            if optional and error.status == 404:
                return None, {'observed_at': now(), 'http_status': 404, 'response_sha256': None}
            raise
        document = json.loads(raw)
        if not isinstance(document, dict):
            raise ValueError('Tracker returned an unsupported repository or ref document')
        return document, {'observed_at': now(), 'http_status': 200, 'response_sha256': hashlib.sha256(raw).hexdigest()}

    @abstractmethod
    def repository(self) -> dict:
        """Read this configured repository's native identity without resolving branches."""

    @abstractmethod
    def repository_refs(self, head_branch: str, base_branch: str) -> dict:
        """Read two refs after export-owner branch validation; no publication receipt or CAS."""

    @abstractmethod
    def review_path(self, repository: dict, number: str) -> str:
        """Address one explicitly selected native PR/MR, with no list or search."""

    @abstractmethod
    def review_request(self, document: dict, repository: dict, number: str) -> dict:
        """Map native review fields and verify both endpoints belong to this repository."""

    @abstractmethod
    def review_commits(self, review: dict) -> dict:
        """Interpret an observed review's exact base/head and optional required merge-base."""

    def read_review_request(self, repository: dict, number: str) -> dict:
        self._identifier(number)
        path = self.review_path(repository, number)
        document, receipt = self._document(path)
        try:
            if document is None:
                raise ValueError('Missing review request document')
            review = self.review_request(document, repository, number)
            observed = {'schema_version': 1,
                'source': issue_sources.tracker_identity(self.binding),
                'repository': {'native_id': repository['native_id'], 'node_id': repository.get('node_id'),
                               'project': repository['project']},
                'review': review, 'response': {**receipt, 'request_url': self.api_url + path}, 'context_only': True}
            contracts.validate(observed, contracts.REVIEW_REQUEST, 'Review request observation')
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ValueError('Tracker returned an unsupported or different review request') from None
        return observed

    def read(self, issue_id: str, *, authenticated: bool = False) -> dict:
        self._identifier(issue_id)
        raw, headers = self._request('GET', self.path(issue_id), authenticated=authenticated)
        try:
            document = json.loads(raw)
            if not isinstance(document, dict) or not isinstance(document['labels'], list):
                raise ValueError('Invalid issue labels')
            number, issue = self.issue(document)
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ValueError('Tracker returned an invalid issue document') from None
        if type(number) is not int or number != int(issue_id):
            raise ValueError('Tracker returned a different issue number or iid')
        observed = {'schema_version': 1, 'source': {'provider': self.binding['tool'], 'api_url': self.api_url,
                    'project': self.binding['project'], 'issue_id': issue_id}, 'issue': issue,
                    'response': {'sha256': hashlib.sha256(raw).hexdigest(), 'etag': headers.get('ETag')}, 'context_only': True}
        contracts.validate(observed, contracts.ISSUE_OBSERVATION, 'Issue observation')
        return observed

    def _authenticated_headers(self) -> dict:
        if self._write_headers is None:
            if not self.binding.get('token_env'):
                raise ValueError('Authenticated tracker read requires an external token_env binding')
            self._write_headers = self.headers()
        return self._write_headers


class GitHubBackend(IssueBackend):
    token_header = 'Authorization'  # noqa: S105  # HTTP header name, not a secret

    def path(self, issue_id: str) -> str:
        return '/repos/' + quote(self.binding['project'], safe='/') + '/issues/' + issue_id

    def headers(self) -> dict:
        return {**super().headers(), 'Accept': 'application/vnd.github+json',
                'X-GitHub-Api-Version': self.binding.get('api_version', '2022-11-28')}

    def token_value(self, token: str) -> str:
        return 'Bearer ' + token

    def issue(self, document: dict) -> tuple[int, dict]:
        if 'pull_request' in document:
            raise ValueError('Select an issue, not a pull request')
        return document['number'], {'native_id': document['id'], 'title': document['title'],
            'body': document['body'] if document['body'] is not None else '', 'state': document['state'],
            'labels': sorted({item if isinstance(item, str) else item['name'] for item in document['labels']}),
            'web_url': document['html_url'], 'updated_at': document['updated_at']}

    def review_path(self, repository: dict, number: str) -> str:
        return '/repos/' + quote(self.binding['project'], safe='/') + '/pulls/' + number

    def review_request(self, document: dict, repository: dict, number: str) -> dict:
        root = self.api_url + '/repos/' + quote(self.binding['project'], safe='/')
        if type(document['number']) is not int or document['number'] != int(number) or document['url'] != root + '/pulls/' + number:
            raise ValueError('Different review request')
        for endpoint in ('head', 'base'):
            native = document[endpoint]['repo']
            if (type(native['id']) is not int or native['id'] != repository['native_id']
                    or native['node_id'] != repository['node_id'] or native['full_name'] != self.binding['project']
                    or native['url'] != root):
                raise ValueError('Cross-repository or missing review endpoint')
        return {'kind': 'pull_request', 'number': number, 'native_id': document['id'], 'node_id': document['node_id'],
            'author_id': document['user']['id'], 'title': document['title'], 'body': document['body'],
            'state': document['state'], 'draft': document['draft'], 'merged': document['merged'],
            'web_url': document['html_url'], 'created_at': document['created_at'], 'updated_at': document['updated_at'],
            'head': {'branch': document['head']['ref'], 'sha': document['head']['sha']},
            'base': {'branch': document['base']['ref'], 'response_sha': document['base']['sha']}, 'diff_refs': None}

    def review_commits(self, review: dict) -> dict:
        if review['merged']:
            raise ValueError('Merged GitHub pull requests require historical comparison data; collection is unsupported')
        return {'base': review['base']['response_sha'], 'head': review['head']['sha'], 'diff_base': None}

    def repository(self) -> dict:
        root = '/repos/' + quote(self.binding['project'], safe='/')
        document, receipt = self._document(root)
        try:
            if (document is None or type(document['id']) is not int or document['id'] < 1
                    or not isinstance(document['node_id'], str) or not document['node_id']
                    or document['full_name'] != self.binding['project'] or document['url'] != self.api_url + root):
                raise ValueError('Different repository')
            repository = {'native_id': document['id'], 'node_id': document['node_id'],
                          'project': document['full_name'], **receipt}
        except (KeyError, TypeError, ValueError):
            raise ValueError('Tracker returned an unsupported or different repository identity') from None
        return repository

    def repository_refs(self, head_branch: str, base_branch: str) -> dict:
        repository = self.repository()
        root = '/repos/' + quote(self.binding['project'], safe='/')
        return {'repository': repository, 'head': self._branch(root, head_branch), 'base': self._branch(root, base_branch)}

    def _branch(self, root: str, branch: str) -> dict:
        ref = 'refs/heads/' + branch
        document, receipt = self._document(root + '/git/ref/heads/' + quote(branch, safe='/'), optional=True)
        if document is None:
            return {'ref': ref, 'sha': None, 'resolution': 'not_found_or_not_visible', **receipt}
        try:
            sha = document['object']['sha']
            if (document['ref'] != ref or document['object']['type'] != 'commit'
                    or document['url'] != self.api_url + root + '/git/refs/heads/' + quote(branch, safe='/')
                    or not isinstance(sha, str) or not re.fullmatch(_FULL_OID, sha)):
                raise ValueError('Different ref')
        except (KeyError, TypeError, ValueError):
            raise ValueError('Tracker returned an unsupported or different exact branch ref') from None
        return {'ref': ref, 'sha': sha, 'resolution': 'resolved', **receipt}


class GitLabBackend(IssueBackend):
    token_header = 'PRIVATE-TOKEN'  # noqa: S105  # HTTP header name, not a secret

    def path(self, issue_id: str) -> str:
        return '/projects/' + quote(self.binding['project'], safe='') + '/issues/' + issue_id

    def issue(self, document: dict) -> tuple[int, dict]:
        if document['issue_type'] != 'issue':
            raise ValueError('Only ordinary project issues are supported')
        return document['iid'], {'native_id': document['id'], 'title': document['title'],
            'body': document['description'] if document['description'] is not None else '', 'state': document['state'],
            'labels': sorted(set(document['labels'])), 'web_url': document['web_url'], 'updated_at': document['updated_at']}

    def review_path(self, repository: dict, number: str) -> str:
        return '/projects/' + str(repository['native_id']) + '/merge_requests/' + number

    def review_request(self, document: dict, repository: dict, number: str) -> dict:
        if (type(document['iid']) is not int or document['iid'] != int(number)
                or any(type(document[key]) is not int or document[key] != repository['native_id']
                       for key in ('project_id', 'source_project_id', 'target_project_id'))):
            raise ValueError('Different iid or cross-project review request')
        return {'kind': 'merge_request', 'number': number, 'native_id': document['id'], 'node_id': None,
            'author_id': document['author']['id'], 'title': document['title'], 'body': document['description'],
            'state': document['state'], 'draft': document['draft'], 'merged': None,
            'web_url': document['web_url'], 'created_at': document['created_at'], 'updated_at': document['updated_at'],
            'head': {'branch': document['source_branch'], 'sha': document['sha']},
            'base': {'branch': document['target_branch'], 'response_sha': None}, 'diff_refs': document['diff_refs']}

    def review_commits(self, review: dict) -> dict:
        refs = review['diff_refs']
        if not refs or refs['head_sha'] != review['head']['sha']:
            raise ValueError('GitLab review diff_refs are not ready or conflict with the observed head')
        return {'base': refs['start_sha'], 'head': refs['head_sha'], 'diff_base': refs['base_sha']}

    def repository(self) -> dict:
        document, receipt = self._document('/projects/' + quote(self.binding['project'], safe=''))
        try:
            if (document is None or type(document['id']) is not int or document['id'] < 1
                    or document['path_with_namespace'] != self.binding['project']):
                raise ValueError('Different repository')
            repository = {'native_id': document['id'], 'project': document['path_with_namespace'], **receipt}
        except (KeyError, TypeError, ValueError):
            raise ValueError('Tracker returned an unsupported or different repository identity') from None
        return repository

    def repository_refs(self, head_branch: str, base_branch: str) -> dict:
        repository = self.repository()
        root = '/projects/' + str(repository['native_id'])
        return {'repository': repository, 'head': self._branch(root, head_branch), 'base': self._branch(root, base_branch)}

    def _branch(self, root: str, branch: str) -> dict:
        ref = 'refs/heads/' + branch
        document, receipt = self._document(root + '/repository/branches/' + quote(branch, safe=''), optional=True)
        if document is None:
            return {'ref': ref, 'sha': None, 'resolution': 'not_found_or_not_visible', **receipt}
        try:
            sha = document['commit']['id']
            if document['name'] != branch or not isinstance(sha, str) or not re.fullmatch(_FULL_OID, sha):
                raise ValueError('Different branch')
        except (KeyError, TypeError, ValueError):
            raise ValueError('Tracker returned an unsupported or different exact branch ref') from None
        return {'ref': ref, 'sha': sha, 'resolution': 'resolved', **receipt}


_BACKENDS = {'github': GitHubBackend, 'gitlab': GitLabBackend}


def for_binding(binding: dict) -> IssueBackend:
    try:
        implementation = _BACKENDS[binding['tool']]
    except KeyError:
        raise ValueError('Select a GitHub or GitLab tracker binding to read issues') from None
    return implementation(binding)
