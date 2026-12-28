import asyncio
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import importlib.util
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
import unittest
from apps.api.guarded_media import MediaStreamInterrupted
from apps.api.auth_store import LOGIN_SOURCE_FAILURE_LIMIT
from apps.api.instance_identity import bind, components
from workers.media import local_worker as worker
from pathlib import Path

from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
import uvicorn

spec = importlib.util.spec_from_file_location('cutflow_api_auth', Path(__file__).resolve().parents[1] / 'apps/api/main.py')
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)


class OwnedApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.auth = api.AuthStore(root / 'auth.sqlite')
        api.app.state.auth = self.auth
        api.app.state.revisions = api.LocalRevisions(root / 'projects.sqlite')
        api.app.state.uploads = api.LocalUploads(root / 'uploads')
        api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
        api.app.state.artifact_dir = root / 'artifacts'
        api.app.state.artifact_dir.mkdir()
        identity = bind(components(root / 'projects.sqlite', root / 'jobs.sqlite', root / 'uploads', root / 'artifacts', root / 'auth.sqlite'))
        env = patch.dict(os.environ, {'CUTFLOW_INSTANCE_ID': identity, 'CUTFLOW_RECOVERY_ID': ''})
        env.start()
        self.addCleanup(env.stop)
        api.app.state.model = None
        self.a, self.b = self.auth.create_account(), self.auth.create_account()
        self.client_a, self.client_b = self.login(self.a), self.login(self.b)
        probe = patch.object(api, 'probe_media', return_value={'durationMs': 60000})
        probe.start()
        self.addCleanup(probe.stop)

    def tearDown(self):
        api.app.state.auth = api.app.state.revisions = api.app.state.uploads = None
        api.app.state.jobs = api.app.state.artifact_dir = api.app.state.model = None

    def login(self, account):
        invite = self.auth.issue_invitation(account)
        client = TestClient(api.app, headers={'X-Cutflow-Login': '1'})
        response = client.post('/api/local/session', json={'invitation': invite})
        self.assertEqual(response.status_code, 200)
        self.csrf = response.json()['csrfToken']
        client.headers.update({'X-Cutflow-CSRF': response.json()['csrfToken'], 'Origin': 'http://testserver'})
        return client

    def create_project(self, client, key):
        response = client.post('/api/local/projects', headers={'Idempotency-Key': key}, json={
            'durationMs': 45000, 'topic': '窗边布光', 'requiredKeyword': '阴天',
            'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天的窗边布光很柔和。'}],
            'cues': [{'id': 'c1', 'startMs': 0, 'endMs': 1000, 'text': '阴天'}]})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_discard_failure_returns_retryable_error_and_hides_closed_session(self):
        data = b'partially-uploaded-video'
        body = {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
        headers = {'Idempotency-Key': 'discard-test'}
        upload = self.client_a.post('/api/local/uploads', headers=headers, json=body).json()['id']
        path = api.app.state.uploads._path(upload)
        self.assertEqual(self.client_a.patch(f'/api/local/uploads/{upload}',
            headers={'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}, content=data[:5]).status_code, 200)
        original = type(path).unlink
        def locked(candidate, *args, **kwargs):
            if candidate == path:
                raise PermissionError('locked')
            return original(candidate, *args, **kwargs)
        with patch.object(type(path), 'unlink', locked):
            response = self.client_a.delete(f'/api/local/uploads/{upload}')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['detail']['code'], 'DISCARD_PENDING')
        self.assertEqual(self.client_a.get(f'/api/local/uploads/{upload}').status_code, 410)
        self.assertEqual(self.client_a.post('/api/local/uploads', headers=headers, json=body).status_code, 410)
        self.assertEqual(self.client_b.get(f'/api/local/uploads/{upload}').status_code, 404)
        self.assertEqual(self.client_b.delete(f'/api/local/uploads/{upload}').status_code, 404)
        self.assertEqual(self.client_a.post(f'/api/local/uploads/{upload}/finish').status_code, 409)
        self.assertEqual(self.client_a.delete(f'/api/local/uploads/{upload}').status_code, 204)
        self.assertFalse(path.exists())
        created = self.client_a.post('/api/local/uploads', headers=headers, json=body)
        self.assertEqual(created.status_code, 201, created.text)
        self.assertNotEqual(created.json()['id'], upload)

    def test_prefix_corruption_is_reported_without_cross_account_access_or_data_loss(self):
        data = b'private-upload-bytes'
        body = {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
        upload = self.client_a.post('/api/local/uploads', headers={'Idempotency-Key': 'prefix-test'}, json=body).json()['id']
        url = f'/api/local/uploads/{upload}'
        first = {'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}
        self.assertEqual(self.client_a.patch(url, headers=first, content=data[:5]).status_code, 200)
        path = api.app.state.uploads._path(upload)
        path.write_bytes(b'X' + data[1:5])
        next_headers = {'Upload-Offset': '5', 'Content-Type': 'application/octet-stream'}
        blocked = self.client_a.patch(url, headers=next_headers, content=data[5:])
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json()['detail']['code'], 'PREFIX_CORRUPT')
        self.assertEqual(self.client_a.get(url).json()['offset'], 5)
        self.assertEqual(path.read_bytes(), b'X' + data[1:5])
        self.assertEqual(self.client_b.patch(url, headers=next_headers, content=data[5:]).status_code, 404)
        self.assertEqual(self.client_a.delete(url).status_code, 204)
        with api.app.state.uploads.connect() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM upload_integrity WHERE upload_id=?', (upload,)).fetchone())
            self.assertIsNone(db.execute('SELECT 1 FROM upload_integrity_segments WHERE upload_id=?', (upload,)).fetchone())

    def test_missing_upload_is_not_recreated_by_resume(self):
        data = b'private-upload-bytes'
        upload = self.client_a.post('/api/local/uploads', headers={'Idempotency-Key': 'missing-test'},
                                    json={'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}).json()['id']
        url = f'/api/local/uploads/{upload}'
        headers = {'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}
        self.assertEqual(self.client_a.patch(url, headers=headers, content=data[:5]).status_code, 200)
        path = api.app.state.uploads._path(upload)
        path.unlink()
        headers['Upload-Offset'] = '5'
        self.assertEqual(self.client_b.patch(url, headers=headers, content=data[5:]).status_code, 404)
        result = self.client_a.patch(url, headers=headers, content=data[5:])
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()['detail']['code'], 'DATA_MISSING')
        self.assertFalse(path.exists())
        self.assertEqual(self.client_a.get(url).json()['offset'], 5)

    def test_opt_in_upload_coordination_is_account_scoped_and_preserves_legacy(self):
        data = b'shared-progress'
        body = {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'joinExisting': True}
        def create(client, key, payload=body):
            response = client.post('/api/local/uploads', headers={'Idempotency-Key': key}, json=payload)
            self.assertEqual(response.status_code, 201, response.text)
            return response.json()['id']
        first = create(self.client_a, 'a-first')
        second = create(self.client_a, 'a-second')
        other = create(self.client_b, 'b-first')
        self.assertEqual(first, second)
        self.assertNotEqual(first, other)
        legacy = create(self.client_a, 'legacy', {'size': len(data), 'sha256': body['sha256']})
        self.assertNotEqual(legacy, first)
        url = f'/api/local/uploads/{first}'
        headers = {'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}
        self.assertEqual(self.client_a.patch(url, headers=headers, content=data).status_code, 200)
        conflict = self.client_a.patch(url, headers=headers, content=data)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()['detail']['code'], 'OFFSET_CONFLICT')
        self.assertEqual(self.client_a.post(url + '/finish').status_code, 200)
        # Completed assets are not automatically merged with a new upload.
        self.assertEqual(create(self.client_a, 'after-complete'), legacy)
        self.assertNotEqual(create(self.client_a, 'after-complete'), first)
        new_data = b'another-source'
        new_body = {'size': len(new_data), 'sha256': hashlib.sha256(new_data).hexdigest(), 'joinExisting': True}
        open_one = create(self.client_a, 'open-one', new_body)
        self.assertEqual(create(self.client_a, 'open-two', new_body), open_one)
        self.assertEqual(self.client_a.delete(f'/api/local/uploads/{open_one}').status_code, 204)
        self.assertEqual(self.client_a.get(f'/api/local/uploads/{open_one}').status_code, 404)
        self.assertEqual(self.client_b.get(f'/api/local/uploads/{other}').status_code, 200)
        self.assertEqual(self.client_a.post('/api/local/uploads', headers={'Idempotency-Key': 'bad-flag'},
            json={**body, 'joinExisting': 'true'}).status_code, 422)

    def test_keyword_precheck_is_not_authority_for_saving_project(self):
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 20000, 'text': '阴天的窗边。'},
                     {'id': 's2', 'startMs': 20000, 'endMs': 40000, 'text': '窗边布光。'}]
        response = self.client_a.post('/api/local/projects', headers={'Idempotency-Key': 'keyword-project'}, json={
            'durationMs': 40000, 'topic': '窗边', 'requiredKeyword': '阴天', 'targetSec': 30,
            'sentences': sentences, 'cues': sentences})
        self.assertEqual(response.status_code, 201, response.text)
        project = response.json()
        fake = [{'id': 's2', 'startMs': 20000, 'endMs': 40000, 'text': '阴天的窗边布光。'}]
        check = {'firstSentenceId': 's2', 'lastSentenceId': 's2', 'requiredKeyword': '阴天', 'sentences': fake}
        self.assertEqual(TestClient(api.app).post('/api/local/edit/keyword-check', json=check).status_code, 401)
        no_csrf = TestClient(api.app)
        no_csrf.cookies.update(self.client_a.cookies)
        self.assertEqual(no_csrf.post('/api/local/edit/keyword-check', json=check).status_code, 403)
        self.assertEqual(self.client_a.post('/api/local/edit/keyword-check', json=check).json(), {'matched': True})
        path = f"/api/local/projects/{project['id']}/revisions"
        body = {'intentId': project['intentId'], 'baseRevision': 0, 'firstSentenceId': 's2', 'lastSentenceId': 's2',
                'layout': 'contain', 'captionOverrides': [{'cueId': 's2', 'text': '阴天的窗边布光。'}]}
        other = self.client_b.post(path, headers={'Idempotency-Key': 'other-save'}, json=body)
        self.assertEqual(other.status_code, 404)
        rejected = self.client_a.post(path, headers={'Idempotency-Key': 'own-save'}, json=body)
        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual(rejected.json()['detail']['code'], 'KEYWORD_MISSING')
        self.assertEqual(self.client_a.get(f"/api/local/projects/{project['id']}").json()['revision'], 0)

    def test_session_status_and_csrf_cookie(self):
        client = TestClient(api.app, headers={'X-Cutflow-Login': '1'})
        self.assertEqual(client.get('/api/local/session').json(), {'authRequired': True, 'authenticated': False})
        invite = self.auth.issue_invitation(self.a)
        response = client.post('/api/local/session', json={'invitation': invite})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        status = client.get('/api/local/session')
        self.assertEqual(status.json(), {'authRequired': True, 'authenticated': True, 'accountId': self.a})
        self.assertEqual(status.headers['Cache-Control'], 'no-store')
        project_response = client.get('/api/local/projects')
        self.assertEqual(project_response.headers['X-Cutflow-Account'], self.a)
        self.assertEqual(project_response.headers['Cache-Control'], 'no-store')
        missing = client.get('/api/local/projects/' + 'f' * 32)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.headers['X-Cutflow-Account'], self.a)
        self.assertNotIn('X-Cutflow-Account', TestClient(api.app).get('/api/local/projects').headers)
        cookies = response.headers.get_list('set-cookie')
        session_cookie = next(c for c in cookies if c.startswith('cutflow_session='))
        csrf_cookie = next(c for c in cookies if c.startswith('cutflow_csrf='))
        self.assertIn('HttpOnly', session_cookie)
        self.assertIn('SameSite=strict', session_cookie)
        self.assertNotIn('HttpOnly', csrf_cookie)
        self.assertIn('SameSite=strict', csrf_cookie)
        self.assertIn('csrfToken', response.json())

    def test_expected_account_fences_stale_workspace_before_mutations(self):
        data = b'cross-account-source'
        upload_body = {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
        project_body = {'durationMs': 45000, 'topic': '旧账号的未保存内容', 'requiredKeyword': '',
                        'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '不应跨账号保存'}], 'cues': []}
        stale = {'X-Cutflow-Expected-Account': self.a}
        for response in (
            self.client_b.post('/api/local/uploads', headers=stale, json=upload_body),
            self.client_b.post('/api/local/projects', headers={**stale, 'Idempotency-Key': 'stale-project'}, json=project_body),
            self.client_b.get('/api/local/projects', headers=stale),
            self.client_b.delete('/api/local/session', headers=stale),
        ):
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(response.json()['detail']['code'], 'SESSION_CHANGED')
            self.assertEqual(response.headers['X-Cutflow-Session-Changed'], '1')
            self.assertNotIn('X-Cutflow-Account', response.headers)
        self.assertEqual(self.client_b.get('/api/local/session', headers=stale).json()['accountId'], self.b)
        changed_mode = self.client_b.get('/api/local/projects', headers={'X-Cutflow-Expected-Account': 'local'})
        self.assertEqual(changed_mode.status_code, 409)
        self.assertEqual(self.client_b.get('/api/local/projects').json()['projects'], [])
        with api.app.state.uploads.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM uploads WHERE owner_id=?', (self.b,)).fetchone()[0], 0)
        bad_csrf = self.client_b.post('/api/local/uploads',
            headers={'X-Cutflow-Expected-Account': self.b, 'X-Cutflow-CSRF': 'wrong'}, json=upload_body)
        self.assertEqual(bad_csrf.status_code, 403)
        self.assertEqual(bad_csrf.json()['detail']['code'], 'CSRF_FAILED')
        valid = self.client_b.post('/api/local/uploads', headers={'X-Cutflow-Expected-Account': self.b}, json=upload_body)
        self.assertEqual(valid.status_code, 201, valid.text)
        legacy = self.client_b.post('/api/local/uploads', json=upload_body)
        self.assertEqual(legacy.status_code, 201, legacy.text)

    def test_expected_account_handles_local_mode_without_exposing_other_session(self):
        with patch.object(api.app.state, 'auth', None):
            client = TestClient(api.app)
            mismatch = client.get('/api/local/projects', headers={'X-Cutflow-Expected-Account': self.a})
            self.assertEqual(mismatch.status_code, 409)
            self.assertEqual(mismatch.headers['X-Cutflow-Session-Changed'], '1')
            rejected = client.post('/api/local/uploads', headers={'X-Cutflow-Expected-Account': self.a},
                                   json={'size': 1, 'sha256': hashlib.sha256(b'x').hexdigest()})
            self.assertEqual(rejected.status_code, 409)
            with api.app.state.uploads.connect() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM uploads').fetchone()[0], 0)
            self.assertEqual(client.get('/api/local/projects', headers={'X-Cutflow-Expected-Account': 'local'}).status_code, 200)
            self.assertEqual(client.get('/api/local/projects').status_code, 200)
            self.assertEqual(client.get('/api/local/session', headers={'X-Cutflow-Expected-Account': self.a}).status_code, 200)

    def test_project_request_status_is_owner_scoped_and_never_reports_uncommitted_work(self):
        def outcome(client, kind, key, project_id=None):
            params = {'kind': kind}
            if project_id is not None:
                params['projectId'] = project_id
            response = client.get('/api/local/project-request-status', params=params, headers={'Idempotency-Key': key})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()
        self.assertEqual(outcome(self.client_a, 'create', 'recover-create'), {'state': 'unknown'})
        project = self.create_project(self.client_a, 'recover-create')
        project_id = project['id']
        self.assertEqual(outcome(self.client_a, 'create', 'recover-create'),
                         {'state': 'committed', 'projectId': project_id})
        self.assertEqual(outcome(self.client_b, 'create', 'recover-create'), {'state': 'unknown'})
        body = {'intentId': project['intentId'], 'baseRevision': 0, 'firstSentenceId': 's1',
                'lastSentenceId': 's1', 'layout': 'contain', 'captionOverrides': []}
        saved = self.client_a.post(f'/api/local/projects/{project_id}/revisions',
                                   headers={'Idempotency-Key': 'recover-save'}, json=body)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(outcome(self.client_a, 'save', 'recover-save', project_id),
                         {'state': 'committed', 'projectId': project_id, 'revision': 1})
        self.assertEqual(outcome(self.client_a, 'restore', 'recover-save', project_id), {'state': 'unknown'})
        self.assertEqual(outcome(self.client_b, 'save', 'recover-save', project_id), {'state': 'unknown'})
        restored = self.client_a.post(f'/api/local/projects/{project_id}/revisions/restore',
            headers={'Idempotency-Key': 'recover-restore'},
            json={'intentId': project['intentId'], 'baseRevision': 1, 'targetRevision': 1})
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(outcome(self.client_a, 'restore', 'recover-restore', project_id)['revision'], 2)
        self.assertEqual(outcome(self.client_a, 'save', 'recover-restore', project_id), {'state': 'unknown'})
        intent = self.client_a.post(f'/api/local/projects/{project_id}/intent',
            headers={'Idempotency-Key': 'recover-intent'}, json={'baseIntentId': project['intentId'],
                'topic': '新目标', 'targetSec': 45, 'requiredKeyword': ''})
        self.assertEqual(intent.status_code, 200, intent.text)
        self.assertEqual(outcome(self.client_a, 'intent', 'recover-intent', project_id),
                         {'state': 'committed', 'projectId': project_id, 'intentId': intent.json()['intentId']})
        # Historical results are reported without returning transcripts or edits.
        self.assertEqual(outcome(self.client_a, 'save', 'recover-save', project_id)['revision'], 1)
        self.assertEqual(self.client_a.delete(f'/api/local/projects/{project_id}',
                         headers={'X-Cutflow-Confirm': 'delete'}).status_code, 202)
        self.assertEqual(outcome(self.client_a, 'create', 'recover-create'), {'state': 'unknown'})
        self.assertEqual(outcome(self.client_a, 'save', 'recover-save', project_id), {'state': 'unknown'})
        expiring = self.create_project(self.client_a, 'recover-expiring')
        with api.app.state.revisions.connect() as db:
            db.execute('UPDATE projects SET expires_at=unixepoch()-1 WHERE id=?', (expiring['id'],))
        self.assertEqual(outcome(self.client_a, 'create', 'recover-expiring'), {'state': 'unknown'})
        self.assertEqual(TestClient(api.app).get('/api/local/project-request-status', params={'kind': 'create'},
                         headers={'Idempotency-Key': 'recover-create'}).status_code, 401)

    def test_project_request_status_rejects_invalid_parameters(self):
        for params in ({'kind': 'create', 'projectId': 'a' * 32}, {'kind': 'save'},
                       {'kind': 'save', 'projectId': '../other'}, {'kind': 'other'}):
            result = self.client_a.get('/api/local/project-request-status', params=params,
                                       headers={'Idempotency-Key': 'key'})
            self.assertEqual(result.status_code, 422)
    def test_unauthenticated_and_invalid_invitation_are_rejected(self):
        anonymous = TestClient(api.app, headers={'X-Cutflow-Login': '1'})
        self.assertEqual(anonymous.get('/api/local/projects').status_code, 401)
        self.assertEqual(anonymous.get('/api/local/projects').json()['detail']['code'], 'UNAUTHENTICATED')
        self.assertEqual(anonymous.post('/api/local/session', json={'invitation': 'bad'}).status_code, 401)
        self.assertEqual(anonymous.post('/api/local/projects', headers={'Idempotency-Key': 'x'}, json={}).status_code, 401)
        self.assertEqual(TestClient(api.app).get('/health').status_code, 200)

    def test_login_rejects_cross_origin_without_consuming_invitation(self):
        client = TestClient(api.app, headers={'X-Cutflow-Login': '1'})
        invite = self.auth.issue_invitation(self.a)
        for origin in ('http://evil.example', 'https://testserver', 'null', 'http://testserver/path', 'http://[bad'):
            response = client.post('/api/local/session', headers={'Origin': origin}, json={'invitation': invite})
            self.assertEqual(response.status_code, 403, origin)
        self.assertEqual(client.post('/api/local/session', headers={'Origin': 'http://testserver'},
                                     json={'invitation': invite}).status_code, 200)

    def test_login_header_and_session_rotation(self):
        client = TestClient(api.app)
        invite = self.auth.issue_invitation(self.a)
        self.assertEqual(client.post('/api/local/session', json={'invitation': invite}).status_code, 403)
        self.assertEqual(client.post('/api/local/session', headers={'X-Cutflow-Login': '1'},
                                     json={'invitation': invite}).status_code, 200)
        old_token = client.cookies.get('cutflow_session')
        self.assertEqual(client.post('/api/local/session', headers={'X-Cutflow-Login': '1'},
                                     json={'invitation': 'bad'}).status_code, 401)
        self.assertEqual(self.auth.authenticate(old_token), self.a)
        second_invite = self.auth.issue_invitation(self.b)
        self.assertEqual(client.post('/api/local/session', headers={'X-Cutflow-Login': '1'},
                                     json={'invitation': second_invite}).status_code, 200)
        self.assertIsNone(self.auth.authenticate(old_token))
        self.assertEqual(self.auth.authenticate(client.cookies.get('cutflow_session')), self.b)

    def test_login_rate_limit_returns_retry_after_without_consuming_invitation(self):
        client = TestClient(api.app, headers={'X-Cutflow-Login': '1'})
        invite = self.auth.issue_invitation(self.a)
        for _ in range(LOGIN_SOURCE_FAILURE_LIMIT):
            self.assertEqual(client.post('/api/local/session', json={'invitation': 'bad'}).status_code, 401)
        blocked = client.post('/api/local/session', json={'invitation': invite})
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json()['detail']['code'], 'LOGIN_RATE_LIMITED')
        self.assertGreater(int(blocked.headers['Retry-After']), 0)
        self.assertNotIn('cutflow_session', client.cookies)
        other = TestClient(api.app, headers={'X-Cutflow-Login': '1'}, client=('10.0.0.2', 50000))
        self.assertEqual(other.post('/api/local/session', json={'invitation': invite}).status_code, 200)
        self.assertEqual(self.auth.authenticate(other.cookies.get('cutflow_session')), self.a)

    def test_login_source_limit_uses_trusted_proxy_header(self):
        previous = api.app.state.trusted_proxies
        api.app.state.trusted_proxies = api.parse_trusted_proxies('10.0.0.1/32')
        try:
            client = TestClient(api.app, headers={'X-Cutflow-Login': '1'}, client=('10.0.0.1', 50000))
            invite = self.auth.issue_invitation(self.a)
            for _ in range(LOGIN_SOURCE_FAILURE_LIMIT):
                self.assertEqual(client.post('/api/local/session', json={'invitation': 'bad'},
                                             headers={'X-Forwarded-For': '198.51.100.10'}).status_code, 401)
            blocked = client.post('/api/local/session', json={'invitation': invite},
                                  headers={'X-Forwarded-For': '198.51.100.10'})
            self.assertEqual(blocked.status_code, 429)
            allowed = client.post('/api/local/session', json={'invitation': invite},
                                  headers={'X-Forwarded-For': '198.51.100.11'})
            self.assertEqual(allowed.status_code, 200)
        finally:
            api.app.state.trusted_proxies = previous

    def test_global_login_failure_limit_spans_sources(self):
        invite = self.auth.issue_invitation(self.a)
        for index in range(10):
            client = TestClient(api.app, headers={'X-Cutflow-Login': '1'},
                                client=(f'10.0.1.{index + 1}', 50000))
            self.assertEqual(client.post('/api/local/session', json={'invitation': 'bad'}).status_code, 401)
        blocked_client = TestClient(api.app, headers={'X-Cutflow-Login': '1'}, client=('10.0.1.200', 50000))
        blocked = blocked_client.post('/api/local/session', json={'invitation': invite})
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json()['detail']['code'], 'LOGIN_RATE_LIMITED')
        self.assertNotIn('cutflow_session', blocked_client.cookies)
        with self.auth.connect() as db:
            db.execute('UPDATE login_failure_window SET started_at=unixepoch()-300')
        self.assertEqual(blocked_client.post('/api/local/session', json={'invitation': invite}).status_code, 200)

    def test_mutations_require_csrf_and_same_origin(self):
        client = TestClient(api.app, headers={'X-Cutflow-Login': '1'})
        invite = self.auth.issue_invitation(self.a)
        session = client.post('/api/local/session', json={'invitation': invite}).json()
        body = {'durationMs': 45000, 'topic': '窗边布光', 'requiredKeyword': '阴天',
                'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天的窗边布光很柔和。'}],
                'cues': []}
        headers = {'Idempotency-Key': 'no-csrf'}
        missing = client.post('/api/local/projects', headers=headers, json=body)
        self.assertEqual(missing.status_code, 403)
        self.assertEqual(missing.json()['detail']['code'], 'CSRF_FAILED')
        wrong = client.post('/api/local/projects', headers={**headers, 'X-Cutflow-CSRF': 'wrong'}, json=body)
        self.assertEqual(wrong.status_code, 403)
        cross = client.post('/api/local/projects', headers={**headers, 'X-Cutflow-CSRF': session['csrfToken'], 'Origin': 'http://evil.example'}, json=body)
        self.assertEqual(cross.status_code, 403)
        self.assertEqual(cross.json()['detail']['code'], 'ORIGIN_MISMATCH')
        ok = client.post('/api/local/projects', headers={**headers, 'X-Cutflow-CSRF': session['csrfToken'], 'Origin': 'http://testserver'}, json=body)
        self.assertEqual(ok.status_code, 201)
        self.assertEqual(client.get('/api/local/projects').status_code, 200)

    def test_two_accounts_are_isolated_across_projects_uploads_and_jobs(self):
        project = self.create_project(self.client_a, 'project-a')
        project_id = project['id']
        self.client_a.post(f'/api/local/projects/{project_id}/revisions', headers={'Idempotency-Key': 'save-a'}, json={
            'intentId': project['intentId'], 'baseRevision': 0, 'firstSentenceId': 's1', 'lastSentenceId': 's1',
            'layout': 'contain', 'captionOverrides': []})
        data = b'private video bytes'
        upload = self.client_a.post('/api/local/uploads', headers={'Idempotency-Key': 'upload-a'},
                                    json={'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}).json()['id']
        self.client_a.patch(f'/api/local/uploads/{upload}', headers={'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}, content=data)
        self.client_a.post(f'/api/local/uploads/{upload}/finish')
        preview = self.client_a.post(f'/api/local/projects/{project_id}/previews', headers={'Idempotency-Key': 'preview-a'},
                                     json={'intentId': project['intentId'], 'revision': 1})
        self.assertEqual(preview.status_code, 409)  # Project has no bound upload; still not visible to B.
        self.assertEqual(self.client_b.get(f'/api/local/projects/{project_id}').status_code, 404)
        self.assertEqual(self.client_b.get(f'/api/local/projects/{project_id}/revisions').status_code, 404)
        self.assertEqual(self.client_b.get(f'/api/local/projects/{project_id}/revisions/1').status_code, 404)
        self.assertEqual(self.client_b.get(f'/api/local/projects/{project_id}/revisions/1/subtitles.srt').status_code, 404)
        srt = self.client_a.get(f'/api/local/projects/{project_id}/revisions/1/subtitles.srt')
        self.assertEqual(srt.status_code, 200)
        self.assertIn('阴天', srt.text)
        self.assertEqual(self.client_b.get(f'/api/local/projects/{project_id}/jobs').status_code, 404)
        self.assertEqual(self.client_b.post(f'/api/local/projects/{project_id}/revisions', headers={'Idempotency-Key': 'save-b'}, json={
            'intentId': project['intentId'], 'baseRevision': 1, 'firstSentenceId': 's1', 'lastSentenceId': 's1',
            'layout': 'contain', 'captionOverrides': []}).status_code, 404)
        self.assertEqual(self.client_b.post(f'/api/local/projects/{project_id}/intent', headers={'Idempotency-Key': 'intent-b'}, json={
            'baseIntentId': project['intentId'], 'topic': '新主题', 'targetSec': 30, 'requiredKeyword': ''}).status_code, 404)
        self.assertEqual(self.client_b.post(f'/api/local/projects/{project_id}/revisions/restore', headers={'Idempotency-Key': 'restore-b'}, json={
            'intentId': project['intentId'], 'baseRevision': 1, 'targetRevision': 1}).status_code, 404)
        self.assertEqual(self.client_b.delete(f'/api/local/projects/{project_id}', headers={'X-Cutflow-Confirm': 'delete'}).status_code, 404)
        self.assertEqual(self.client_b.get(f'/api/local/uploads/{upload}').status_code, 404)
        self.assertEqual(self.client_b.get(f'/api/local/uploads/{upload}/media').status_code, 404)
        self.assertEqual(self.client_b.patch(f'/api/local/uploads/{upload}', headers={'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}, content=data).status_code, 404)
        self.assertEqual(self.client_b.post(f'/api/local/uploads/{upload}/finish').status_code, 404)
        self.assertEqual(self.client_b.delete(f'/api/local/uploads/{upload}').status_code, 404)
        owned_upload = self.client_a.get(f'/api/local/uploads/{upload}')
        self.assertEqual(owned_upload.status_code, 200)
        self.assertEqual(owned_upload.json()['sha256'], hashlib.sha256(data).hexdigest())
        self.assertEqual(self.client_a.get(f'/api/local/uploads/{upload}/media').status_code, 200)
        self.assertEqual(self.client_a.get('/api/local/projects').json()['projects'][0]['id'], project_id)
        self.assertEqual(self.client_b.get('/api/local/projects').json()['projects'], [])
        self.assertEqual(self.client_a.get(f'/api/local/projects/{project_id}').status_code, 200)

    def test_project_availability_respects_owner_and_lifecycle(self):
        project = self.create_project(self.client_a, 'availability')
        url = f"/api/local/projects/{project['id']}/availability"
        live = self.client_a.get(url)
        self.assertEqual(live.status_code, 204)
        self.assertEqual(live.content, b'')
        self.assertEqual(live.headers['Cache-Control'], 'no-store')
        self.assertEqual(self.client_b.get(url).status_code, 404)
        self.assertEqual(self.client_a.get('/api/local/projects/' + 'f' * 32 + '/availability').status_code, 404)
        with api.app.state.revisions.connect() as db:
            db.execute('UPDATE projects SET expires_at=unixepoch()-1 WHERE id=?', (project['id'],))
        self.assertEqual(self.client_a.get(url).status_code, 404)
        another = self.create_project(self.client_a, 'availability-delete')
        deleted_url = f"/api/local/projects/{another['id']}/availability"
        self.assertEqual(self.client_a.get(deleted_url).status_code, 204)
        self.assertEqual(self.client_a.delete(f"/api/local/projects/{another['id']}",
                         headers={'X-Cutflow-Confirm': 'delete'}).status_code, 202)
        self.assertEqual(self.client_a.get(deleted_url).status_code, 404)

    def test_owner_scoped_jobs_media_cancel_and_deletion_receipts(self):
        data = b'video'
        upload = self.client_a.post('/api/local/uploads', json={'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}).json()['id']
        self.client_a.patch(f'/api/local/uploads/{upload}', headers={'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}, content=data)
        self.client_a.post(f'/api/local/uploads/{upload}/finish')
        project = self.client_a.post('/api/local/projects', headers={'Idempotency-Key': 'bound-project'}, json={
            'durationMs': 45000, 'uploadId': upload, 'topic': '窗边布光', 'requiredKeyword': '阴天',
            'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天的窗边布光很柔和。'}],
            'cues': [{'id': 'c1', 'startMs': 0, 'endMs': 1000, 'text': '阴天'}]}).json()
        project_id = project['id']
        self.client_a.post(f'/api/local/projects/{project_id}/revisions', headers={'Idempotency-Key': 'rev-1'}, json={
            'intentId': project['intentId'], 'baseRevision': 0, 'firstSentenceId': 's1', 'lastSentenceId': 's1',
            'layout': 'contain', 'captionOverrides': []})
        preview = self.client_a.post(f'/api/local/projects/{project_id}/previews', headers={'Idempotency-Key': 'preview-1'},
                                     json={'intentId': project['intentId'], 'revision': 1})
        self.assertEqual(preview.status_code, 202, preview.text)
        job_id = preview.json()['jobId']
        self.assertEqual(self.client_b.get(f'/api/local/jobs/{job_id}').status_code, 404)
        self.assertEqual(self.client_b.post(f'/api/local/jobs/{job_id}/cancel').status_code, 404)
        self.assertEqual(self.client_b.get(f'/api/local/jobs/{job_id}/media').status_code, 404)
        self.assertEqual(self.client_a.get(f'/api/local/jobs/{job_id}').json()['state'], 'QUEUED')
        self.assertEqual(self.client_a.post(f'/api/local/jobs/{job_id}/cancel').status_code, 200)
        self.assertEqual(self.client_a.delete(f'/api/local/projects/{project_id}', headers={'X-Cutflow-Confirm': 'delete'}).status_code, 202)
        self.assertEqual(len(self.client_a.get('/api/local/deletions').json()['deletions']), 1)
        self.assertEqual(self.client_b.get('/api/local/deletions').json()['deletions'], [])
        self.assertEqual(self.client_b.get(f'/api/local/projects/{project_id}').status_code, 404)

    def test_cross_account_upload_cannot_be_bound_to_another_project(self):
        data = b'private video'
        upload = self.client_a.post('/api/local/uploads', json={'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}).json()['id']
        self.client_a.patch(f'/api/local/uploads/{upload}', headers={'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}, content=data)
        self.client_a.post(f'/api/local/uploads/{upload}/finish')
        response = self.client_b.post('/api/local/projects', headers={'Idempotency-Key': 'steal'}, json={
            'durationMs': 45000, 'uploadId': upload, 'topic': '窗边布光',
            'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天的窗边布光很柔和。'}], 'cues': []})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.client_b.get('/api/local/projects').json()['projects'], [])

    def test_project_creation_racing_last_reference_retirement(self):
        data = b'private video'
        upload = self.client_a.post('/api/local/uploads', json={
            'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}).json()['id']
        self.assertEqual(self.client_a.patch(f'/api/local/uploads/{upload}',
                         headers={'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}, content=data).status_code, 200)
        self.assertEqual(self.client_a.post(f'/api/local/uploads/{upload}/finish').status_code, 200)
        body = {'durationMs': 45000, 'uploadId': upload, 'topic': '窗边布光',
                'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天'}], 'cues': []}
        first = self.client_a.post('/api/local/projects', headers={'Idempotency-Key': 'first'}, json=body)
        self.assertEqual(first.status_code, 201)
        project_id = first.json()['id']
        other_client = self.login(self.a)
        inside, resume = threading.Event(), threading.Event()
        def probe(_path):
            inside.set()
            if not resume.wait(5):
                raise TimeoutError('probe was not released')
            return {'durationMs': 60000}
        with patch.object(api, 'probe_media', side_effect=probe), ThreadPoolExecutor(max_workers=1) as pool:
            creation = pool.submit(other_client.post, '/api/local/projects',
                                   headers={'Idempotency-Key': 'second'}, json=body)
            try:
                self.assertTrue(inside.wait(5))
                deleted = self.client_a.delete(f'/api/local/projects/{project_id}',
                                               headers={'X-Cutflow-Confirm': 'delete'})
                self.assertEqual(deleted.status_code, 202)
            finally:
                resume.set()
            result = creation.result(timeout=5)
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()['detail']['code'], 'UPLOAD_UNAVAILABLE')
        self.assertEqual(self.client_a.get('/api/local/projects').json()['projects'], [])
        self.assertEqual(self.client_a.get(f'/api/local/uploads/{upload}').status_code, 404)

    def test_analysis_creation_serializes_with_last_project_deletion(self):
        data = b'private video'
        upload = self.client_a.post('/api/local/uploads', json={
            'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}).json()['id']
        self.client_a.patch(f'/api/local/uploads/{upload}', headers={
            'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}, content=data)
        self.client_a.post(f'/api/local/uploads/{upload}/finish')
        project = self.client_a.post('/api/local/projects', headers={'Idempotency-Key': 'project'}, json={
            'durationMs': 45000, 'uploadId': upload, 'topic': '窗边布光',
            'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天'}], 'cues': []}).json()
        api.app.state.model = Path(self.tmp.name)
        other_client = self.login(self.a)
        inside, resume, deleted = threading.Event(), threading.Event(), threading.Event()
        real_create = api.app.state.jobs.create
        def create_job(*args, **kwargs):
            inside.set()
            if not resume.wait(5):
                raise TimeoutError('job creation was not released')
            return real_create(*args, **kwargs)
        def delete_project():
            result = self.client_a.delete(f"/api/local/projects/{project['id']}",
                                          headers={'X-Cutflow-Confirm': 'delete'})
            deleted.set()
            return result
        with patch.object(api.app.state.jobs, 'create', side_effect=create_job), ThreadPoolExecutor(max_workers=2) as pool:
            analysis = pool.submit(other_client.post, '/api/local/analyses',
                                   headers={'Idempotency-Key': 'analysis'},
                                   json={'uploadId': upload, 'topic': '窗边布光', 'targetSec': 45})
            try:
                self.assertTrue(inside.wait(5))
                deletion = pool.submit(delete_project)
                self.assertFalse(deleted.wait(0.2))
            finally:
                resume.set()
            created = analysis.result(timeout=5)
            self.assertEqual(deletion.result(timeout=5).status_code, 202)
        self.assertEqual(created.status_code, 202, created.text)
        job_id = created.json()['jobId']
        self.assertEqual(self.client_a.get(f'/api/local/jobs/{job_id}').status_code, 404)
        retry = self.client_a.post('/api/local/analyses', headers={'Idempotency-Key': 'retry'},
                                   json={'uploadId': upload, 'topic': '窗边布光', 'targetSec': 45})
        self.assertEqual(retry.status_code, 409)
        self.assertEqual(retry.json()['detail']['code'], 'UPLOAD_UNAVAILABLE')

    def test_deleting_one_of_two_owned_projects_keeps_shared_upload_available(self):
        data = b'private video'
        upload = self.client_a.post('/api/local/uploads', json={
            'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}).json()['id']
        self.client_a.patch(f'/api/local/uploads/{upload}', headers={
            'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}, content=data)
        self.client_a.post(f'/api/local/uploads/{upload}/finish')
        body = {'durationMs': 45000, 'uploadId': upload, 'topic': '窗边布光',
                'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天'}], 'cues': []}
        first = self.client_a.post('/api/local/projects', headers={'Idempotency-Key': 'first'}, json=body)
        second = self.client_a.post('/api/local/projects', headers={'Idempotency-Key': 'second'}, json=body)
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        self.assertEqual(self.client_a.delete(f"/api/local/projects/{first.json()['id']}",
                         headers={'X-Cutflow-Confirm': 'delete'}).status_code, 202)
        self.assertEqual(self.client_a.get(f"/api/local/projects/{second.json()['id']}").status_code, 200)
        self.assertEqual(self.client_a.get(f'/api/local/uploads/{upload}/media').content, data)
        self.assertEqual(self.client_b.get(f'/api/local/uploads/{upload}/media').status_code, 404)

    def test_shared_source_and_account_isolation_survive_worker_crash_and_recovery(self):
        root = Path(self.tmp.name)
        repo = Path(__file__).resolve().parents[1]
        def upload_media(client, data):
            result = client.post('/api/local/uploads', json={'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()})
            self.assertEqual(result.status_code, 201, result.text)
            upload_id = result.json()['id']
            self.assertEqual(client.patch(f'/api/local/uploads/{upload_id}', content=data,
                headers={'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}).status_code, 200)
            self.assertEqual(client.post(f'/api/local/uploads/{upload_id}/finish').status_code, 200)
            return upload_id
        def project_for(client, upload_id, key):
            response = client.post('/api/local/projects', headers={'Idempotency-Key': key}, json={
                'durationMs': 45000, 'uploadId': upload_id, 'topic': '窗边',
                'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天窗边。'}], 'cues': []})
            self.assertEqual(response.status_code, 201, response.text)
            return response.json()['id']
        def cleanup_process():
            return subprocess.run([sys.executable, str(repo / 'workers/media/local_worker.py'),
                str(root / 'jobs.sqlite'), '--projects', str(root / 'projects.sqlite'),
                '--artifacts', str(root / 'artifacts'), '--uploads', str(root / 'uploads')],
                cwd=repo, capture_output=True, timeout=20)

        source_a, source_b = b'account-a-private', b'account-b-private'
        upload_a, upload_b = upload_media(self.client_a, source_a), upload_media(self.client_b, source_b)
        first = project_for(self.client_a, upload_a, 'shared-first')
        second = project_for(self.client_a, upload_a, 'shared-second')
        other = project_for(self.client_b, upload_b, 'other-account')
        self.assertEqual(self.client_b.get(f'/api/local/uploads/{upload_a}/media').status_code, 404)
        self.assertEqual(self.client_b.delete(f'/api/local/projects/{first}',
                         headers={'X-Cutflow-Confirm': 'delete'}).status_code, 404)
        self.assertEqual(self.client_a.delete(f'/api/local/projects/{first}',
                         headers={'X-Cutflow-Confirm': 'delete'}).status_code, 202)
        cleaned = cleanup_process()
        self.assertEqual(cleaned.returncode, 0, cleaned.stderr.decode(errors='replace'))
        self.assertEqual(self.client_a.get(f'/api/local/projects/{first}').status_code, 404)
        self.assertEqual(self.client_a.get(f'/api/local/projects/{second}').status_code, 200)
        self.assertEqual(self.client_a.get(f'/api/local/uploads/{upload_a}/media').content, source_a)
        self.assertEqual(self.client_b.get(f'/api/local/uploads/{upload_b}/media').content, source_b)

        job_id = api.app.state.jobs.create('analyze', {'uploadId': upload_a, 'topic': '私密主题'}, owner_id=self.a)
        self.assertEqual(self.client_b.get(f'/api/local/jobs/{job_id}').status_code, 404)
        marker = root / 'execution-token'
        script = r'''
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from local_jobs import LocalJobs
jobs = LocalJobs(Path(sys.argv[2]))
job = jobs.claim(kind='analyze')
assert job and job['id'] == sys.argv[3]
Path(sys.argv[4]).write_text(job['token'], encoding='ascii')
scratch = Path(sys.argv[5]) / ('.cf-a-' + job['id'] + '-' + job['token'] + '-abcdefgh')
scratch.mkdir()
(scratch / 'speech.wav').write_bytes(b'partial private audio')
os._exit(73)
'''
        crashed = subprocess.run([sys.executable, '-c', script, str(repo / 'apps/api'), str(root / 'jobs.sqlite'),
                                  job_id, str(marker), str(root / 'artifacts')], cwd=repo, capture_output=True, timeout=20)
        self.assertEqual(crashed.returncode, 73, crashed.stderr.decode(errors='replace'))
        token = marker.read_text(encoding='ascii')
        scratch = root / 'artifacts' / f'.cf-a-{job_id}-{token}-abcdefgh'
        self.assertEqual(self.client_a.delete(f'/api/local/projects/{second}',
                         headers={'X-Cutflow-Confirm': 'delete'}).status_code, 202)
        self.assertEqual(self.client_a.get(f'/api/local/uploads/{upload_a}/media').status_code, 404)
        self.assertEqual(self.client_a.get(f'/api/local/jobs/{job_id}').status_code, 404)
        cleaned = cleanup_process()
        self.assertEqual(cleaned.returncode, 0, cleaned.stderr.decode(errors='replace'))
        self.assertTrue((root / 'uploads' / f'{upload_a}.bin').is_file())
        self.assertTrue((scratch / 'speech.wav').is_file())
        self.assertFalse(api.app.state.jobs.finish(job_id, token, {'transcript': 'late result'}))
        receipts = self.client_a.get('/api/local/deletions').json()['deletions']
        self.assertTrue(any(item.get('blocker') == 'UNCONFIRMED_EXECUTION' for item in receipts))
        self.assertNotIn(token, str(receipts))
        self.assertNotIn(upload_a, str(receipts))
        self.assertNotIn(job_id, str(receipts))
        self.assertNotIn('私密主题', str(receipts))
        self.assertEqual(self.client_b.get('/api/local/deletions').json()['deletions'], [])
        self.assertEqual(self.client_b.get(f'/api/local/projects/{other}').status_code, 200)
        self.assertEqual(self.client_b.get(f'/api/local/uploads/{upload_b}/media').content, source_b)
        report_cmd = [sys.executable, str(repo / 'workers/media/cleanup_report.py'),
                      str(root / 'projects.sqlite'), '--jobs-db', str(root / 'jobs.sqlite')]
        blocked_report = subprocess.run(report_cmd, cwd=repo, capture_output=True, timeout=20)
        self.assertEqual(blocked_report.returncode, 0, blocked_report.stderr.decode(errors='replace'))
        self.assertEqual(json.loads(blocked_report.stdout.decode('utf-8'))['byBlocker']['UNCONFIRMED_EXECUTION'], 1)

        # The test subprocess exited and created no child process; only then is
        # operator confirmation safe in this controlled fixture.
        admin = str(repo / 'workers/media/execution_admin.py')
        listed = subprocess.run([sys.executable, admin, str(root / 'jobs.sqlite'), 'list-project',
                                 str(root / 'projects.sqlite'), second], cwd=repo, capture_output=True, timeout=20,
                                env={**os.environ, 'PYTHONIOENCODING': 'cp1252'})
        self.assertEqual(listed.returncode, 0, listed.stdout.decode('utf-8', errors='replace'))
        scoped = json.loads(listed.stdout.decode('utf-8', errors='strict'))
        self.assertEqual(scoped['scope'], 'project_and_retired_upload')
        self.assertEqual([(item['jobId'], item['token']) for item in scoped['executions']], [(job_id, token)])
        self.assertNotIn(upload_b, str(scoped))
        self.assertNotIn('私密主题', str(scoped))
        command = [sys.executable, admin, str(root / 'jobs.sqlite'), 'confirm-stopped', job_id,
                   '--token-stdin', '--projects-db', str(root / 'projects.sqlite')]
        confirmed = subprocess.run(command, input=(token + '\n').encode('ascii'), cwd=repo, capture_output=True, timeout=20)
        self.assertEqual(confirmed.returncode, 0, confirmed.stdout.decode('utf-8', errors='replace'))
        self.assertTrue(json.loads(confirmed.stdout.decode('utf-8'))['confirmed'])
        self.assertNotIn(token.encode('ascii'), confirmed.stdout + confirmed.stderr)
        repeated = subprocess.run(command, input=token.encode('ascii'), cwd=repo, capture_output=True, timeout=20)
        self.assertEqual(repeated.returncode, 0)
        self.assertFalse(json.loads(repeated.stdout.decode('utf-8'))['confirmed'])
        self.assertNotIn(token.encode('ascii'), repeated.stdout + repeated.stderr)
        cleaned = cleanup_process()
        self.assertEqual(cleaned.returncode, 0, cleaned.stderr.decode(errors='replace'))
        self.assertFalse((root / 'uploads' / f'{upload_a}.bin').exists())
        self.assertFalse(scratch.exists())
        self.assertIsNone(api.app.state.jobs.get(job_id))
        self.assertEqual(self.client_b.get(f'/api/local/uploads/{upload_b}/media').content, source_b)
        receipts = self.client_a.get('/api/local/deletions').json()['deletions']
        self.assertTrue(all(item['state'] == 'RESIDUAL_REVIEW' for item in receipts))
        self.assertNotIn(upload_a, str(receipts))
        self.assertEqual(self.client_b.get('/api/local/deletions').json()['deletions'], [])
        from workers.media.storage_admin import verify_project
        for project_id in (first, second):
            report = verify_project(root / 'projects.sqlite', project_id, root / 'jobs.sqlite',
                                    root / 'uploads' / 'uploads.sqlite', artifacts=root / 'artifacts')
            self.assertEqual(report['association']['status'], 'retained')
            self.assertEqual(report['upload']['uploadId'], upload_a)
            self.assertTrue(report['knownDataCleared'], report)
            verify = subprocess.run([sys.executable, str(repo / 'workers/media/storage_admin.py'), 'verify-project',
                str(root / 'projects.sqlite'), project_id, '--jobs-db', str(root / 'jobs.sqlite'),
                '--uploads-db', str(root / 'uploads/uploads.sqlite'), '--artifacts', str(root / 'artifacts'),
                '--require-clear'], cwd=repo, capture_output=True, timeout=20)
            self.assertEqual(verify.returncode, 0, verify.stdout.decode('utf-8', errors='replace'))
            self.assertTrue(json.loads(verify.stdout.decode('utf-8'))['knownDataCleared'])

    def test_deletion_receipt_reports_unconfirmed_retired_upload_execution(self):
        from workers.media.local_worker import cleanup_once
        data = b'private video'
        upload = self.client_a.post('/api/local/uploads', json={
            'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}).json()['id']
        self.client_a.patch(f'/api/local/uploads/{upload}', headers={
            'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}, content=data)
        self.client_a.post(f'/api/local/uploads/{upload}/finish')
        project = self.client_a.post('/api/local/projects', headers={'Idempotency-Key': 'project'}, json={
            'durationMs': 45000, 'uploadId': upload, 'topic': '秘密主题',
            'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '秘密原话'}], 'cues': []}).json()
        job = api.app.state.jobs.create('analyze', {'uploadId': upload, 'topic': '秘密主题'}, owner_id=self.a)
        execution = api.app.state.jobs.claim(kind='analyze')
        self.assertEqual(execution['id'], job)
        self.assertEqual(self.client_a.delete(f"/api/local/projects/{project['id']}",
                         headers={'X-Cutflow-Confirm': 'delete'}).status_code, 202)
        receipt = self.client_a.get('/api/local/deletions').json()['deletions'][0]
        self.assertEqual(receipt['blocker'], 'UNCONFIRMED_EXECUTION')
        self.assertNotIn(job, str(receipt))
        self.assertNotIn(execution['token'], str(receipt))
        self.assertNotIn(upload, str(receipt))
        self.assertNotIn('秘密', str(receipt))
        self.assertEqual(self.client_b.get('/api/local/deletions').json()['deletions'], [])
        self.assertTrue(api.app.state.jobs.acknowledge_stopped(job, execution['token']))
        receipt = self.client_a.get('/api/local/deletions').json()['deletions'][0]
        self.assertNotIn('blocker', receipt)
        cleanup_once(api.app.state.uploads, api.app.state.jobs, api.app.state.artifact_dir, api.app.state.revisions)
        receipt = self.client_a.get('/api/local/deletions').json()['deletions'][0]
        self.assertEqual(receipt['state'], 'RESIDUAL_REVIEW')
        self.assertNotIn('blocker', receipt)

    def test_deletion_receipt_survives_unavailable_job_diagnostics(self):
        project = self.create_project(self.client_a, 'project')
        self.assertEqual(self.client_a.delete(f"/api/local/projects/{project['id']}",
                         headers={'X-Cutflow-Confirm': 'delete'}).status_code, 202)
        job = api.app.state.jobs.create('preview', {'projectId': project['id']}, owner_id=self.a)
        with api.app.state.jobs.connect() as db:
            db.execute('UPDATE jobs SET payload=? WHERE id=?', ('{invalid', job))
        response = self.client_a.get('/api/local/deletions')
        self.assertEqual(response.status_code, 200)
        receipt = response.json()['deletions'][0]
        self.assertEqual(receipt['state'], 'CLEANING')
        self.assertEqual(receipt['blocker'], 'DIAGNOSTICS_UNAVAILABLE')
        self.assertNotIn(job, str(receipt))
        self.assertEqual(self.client_b.get('/api/local/deletions').json()['deletions'], [])
        with api.app.state.jobs.connect() as db:
            db.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps({'projectId': project['id']}), job))
            db.execute('INSERT INTO job_executions (job_id, token) VALUES (?, ?)', ('f' * 32, 'private-token'))
        response = self.client_a.get('/api/local/deletions')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['deletions'][0]['blocker'], 'DIAGNOSTICS_UNAVAILABLE')
        self.assertNotIn('private-token', response.text)
        self.assertEqual(self.client_b.get('/api/local/deletions').json()['deletions'], [])
        jobs = api.app.state.jobs
        try:
            api.app.state.jobs = None
            receipt = self.client_a.get('/api/local/deletions').json()['deletions'][0]
            self.assertEqual(receipt['blocker'], 'DIAGNOSTICS_UNAVAILABLE')
        finally:
            api.app.state.jobs = jobs

    def test_last_cleanup_attempt_is_owner_scoped_and_clears_after_retry(self):
        from workers.media.local_worker import cleanup_once
        project = self.create_project(self.client_a, 'diagnostic')
        self.assertEqual(self.client_a.delete(f"/api/local/projects/{project['id']}",
                         headers={'X-Cutflow-Confirm': 'delete'}).status_code, 202)
        cleanup_once(api.app.state.uploads, api.app.state.jobs, None, api.app.state.revisions)
        receipt = self.client_a.get('/api/local/deletions').json()['deletions'][0]
        self.assertEqual(receipt['lastAttempt']['reason'], 'CONFIGURATION_REQUIRED')
        self.assertIsInstance(receipt['lastAttempt']['observedAt'], int)
        self.assertEqual(self.client_b.get('/api/local/deletions').json()['deletions'], [])
        cleanup_once(api.app.state.uploads, api.app.state.jobs, api.app.state.artifact_dir, api.app.state.revisions)
        receipt = self.client_a.get('/api/local/deletions').json()['deletions'][0]
        self.assertEqual(receipt['state'], 'RESIDUAL_REVIEW')
        self.assertNotIn('lastAttempt', receipt)

    def test_deletion_receipt_warns_about_conflicting_upload_reference(self):
        data = b'private video'
        upload = self.client_a.post('/api/local/uploads', json={
            'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}).json()['id']
        self.client_a.patch(f'/api/local/uploads/{upload}', headers={
            'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}, content=data)
        self.client_a.post(f'/api/local/uploads/{upload}/finish')
        body = {'durationMs': 45000, 'uploadId': upload, 'topic': '主题',
                'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], 'cues': []}
        first = self.client_a.post('/api/local/projects', headers={'Idempotency-Key': 'first'}, json=body).json()
        second = self.client_a.post('/api/local/projects', headers={'Idempotency-Key': 'second'}, json=body).json()
        self.assertEqual(self.client_a.delete(f"/api/local/projects/{first['id']}",
                         headers={'X-Cutflow-Confirm': 'delete'}).status_code, 202)
        with api.app.state.revisions.connect() as db:
            db.execute('INSERT INTO retiring_uploads (upload_id, retired_at) VALUES (?, unixepoch())', (upload,))
        receipt = self.client_a.get('/api/local/deletions').json()['deletions'][0]
        self.assertEqual(receipt['blocker'], 'CONSISTENCY_REVIEW')
        self.assertNotIn(upload, str(receipt))
        self.assertEqual(self.client_a.get(f"/api/local/projects/{second['id']}").status_code, 200)
        self.assertEqual(self.client_b.get('/api/local/deletions').json()['deletions'], [])

    def test_started_range_stream_and_new_requests_after_project_deletion(self):
        async def read_during_deletion(url, invalidate):
            scope = {'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'},
                     'http_version': '1.1', 'method': 'GET', 'scheme': 'http', 'path': url,
                     'raw_path': url.encode(), 'query_string': b'', 'root_path': '',
                     'headers': [(b'host', b'testserver'), (b'range', b'bytes=0-149999'),
                                 (b'cookie', f"cutflow_session={self.client_a.cookies.get('cutflow_session')}".encode())],
                     'client': ('127.0.0.1', 12345), 'server': ('testserver', 80)}
            received, chunks, status = False, [], []
            async def receive():
                nonlocal received
                if not received:
                    received = True
                    return {'type': 'http.request', 'body': b'', 'more_body': False}
                await asyncio.Event().wait()
            async def send(message):
                if message['type'] == 'http.response.start':
                    status.append(message['status'])
                if message['type'] == 'http.response.body' and message.get('body'):
                    chunks.append(message['body'])
                    if len(chunks) == 1:
                        self.assertTrue(invalidate())
            interrupted = False
            try:
                await asyncio.wait_for(api.app(scope, receive, send), timeout=10)
            except MediaStreamInterrupted:
                interrupted = True
            return status, chunks, interrupted

        for kind in ('upload', 'preview'):
            with self.subTest(kind=kind):
                data = b'v' * 180000
                upload = api.app.state.uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=self.a)
                api.app.state.uploads.append(upload, 0, data, owner_id=self.a)
                api.app.state.uploads.finish(upload, owner_id=self.a)
                project = api.app.state.revisions.create(
                    [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '',
                    upload_id=upload, owner_id=self.a)
                if kind == 'upload':
                    url = f'/api/local/uploads/{upload}/media'
                else:
                    job = api.app.state.jobs.create('preview', {'projectId': project['id']}, owner_id=self.a)
                    attempt = api.app.state.jobs.claim(kind='preview')
                    artifact = f"{job}-{attempt['token']}.mp4"
                    (api.app.state.artifact_dir / artifact).write_bytes(data)
                    self.assertTrue(api.app.state.jobs.finish(job, attempt['token'],
                                    {'projectId': project['id'], 'revision': 1, 'artifact': artifact}))
                    self.assertTrue(api.app.state.jobs.acknowledge_stopped(job, attempt['token']))
                    url = f'/api/local/jobs/{job}/media'
                self.assertEqual(self.client_b.get(url, headers={'Range': 'bytes=0-1'}).status_code, 404)
                status, chunks, interrupted = asyncio.run(read_during_deletion(
                    url, lambda: api.app.state.revisions.begin_deletion(project['id'], owner_id=self.a)))
                self.assertEqual(status, [206])
                self.assertTrue(interrupted)
                self.assertGreater(len(chunks), 0)
                self.assertLess(len(b''.join(chunks)), 150000)
                self.assertEqual(b''.join(chunks), data[:len(b''.join(chunks))])
                self.assertEqual(self.client_a.get(url, headers={'Range': 'bytes=0-1'}).status_code, 404)
                self.assertEqual(self.client_a.get(url).status_code, 404)
        data = b's' * 180000
        upload = api.app.state.uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=self.a)
        api.app.state.uploads.append(upload, 0, data, owner_id=self.a)
        api.app.state.uploads.finish(upload, owner_id=self.a)
        url = f'/api/local/uploads/{upload}/media'
        token = self.client_a.cookies.get('cutflow_session')
        status, chunks, interrupted = asyncio.run(read_during_deletion(url, lambda: self.auth.revoke_session(token)))
        self.assertEqual(status, [206])
        self.assertTrue(interrupted)
        self.assertLess(len(b''.join(chunks)), 150000)
        self.assertEqual(self.client_a.get(url).status_code, 401)

    def test_live_http_stream_is_truncated_after_project_deletion(self):
        data = b'v' * (16 * 1024 * 1024)
        upload = api.app.state.uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=self.a)
        for offset in range(0, len(data), 8 * 1024 * 1024):
            api.app.state.uploads.append(upload, offset, data[offset:offset + 8 * 1024 * 1024], owner_id=self.a)
        api.app.state.uploads.finish(upload, owner_id=self.a)
        project = api.app.state.revisions.create(
            [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '',
            upload_id=upload, owner_id=self.a)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(('127.0.0.1', 0))
        listener.listen(128)
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(api.app, log_level='critical', access_log=False, lifespan='off'))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(server.started)
            origin = f'http://127.0.0.1:{port}'
            token = self.client_a.cookies.get('cutflow_session')
            csrf = self.client_a.headers['X-Cutflow-CSRF']
            with httpx.Client(base_url=origin, cookies={'cutflow_session': token}, timeout=10) as client:
                with client.stream('GET', f'/api/local/uploads/{upload}/media',
                                   headers={'Range': f'bytes=0-{len(data)-1}'}) as response:
                    self.assertEqual(response.status_code, 206)
                    blocks = response.iter_bytes(chunk_size=65536)
                    received = len(next(blocks))
                    deleted = client.delete(f"/api/local/projects/{project['id']}", headers={
                        'Origin': origin, 'X-Cutflow-CSRF': csrf, 'X-Cutflow-Confirm': 'delete'})
                    self.assertEqual(deleted.status_code, 202)
                    interrupted = False
                    try:
                        for block in blocks:
                            received += len(block)
                    except httpx.RemoteProtocolError:
                        interrupted = True
                    self.assertTrue(interrupted)
                    self.assertLess(received, len(data))
                self.assertEqual(client.get(f'/api/local/uploads/{upload}/media',
                                            headers={'Range': 'bytes=0-1'}).status_code, 404)
        finally:
            server.should_exit = True
            thread.join(10)
            listener.close()
        self.assertFalse(thread.is_alive())

    def _retry_fixture(self):
        data = b'retry test video'
        upload = self.client_a.post('/api/local/uploads', json={
            'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}).json()['id']
        self.client_a.patch(f'/api/local/uploads/{upload}', headers={
            'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}, content=data)
        self.client_a.post(f'/api/local/uploads/{upload}/finish')
        project = self.client_a.post('/api/local/projects', headers={'Idempotency-Key': 'retry-project'}, json={
            'durationMs': 45000, 'uploadId': upload, 'topic': '窗边布光', 'requiredKeyword': '阴天',
            'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天窗边布光'}],
            'cues': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天窗边布光'}]}).json()
        base = f"/api/local/projects/{project['id']}"
        saved = self.client_a.post(base + '/revisions', headers={'Idempotency-Key': 'retry-save'}, json={
            'intentId': project['intentId'], 'baseRevision': 0, 'firstSentenceId': 's1', 'lastSentenceId': 's1',
            'layout': 'contain', 'captionOverrides': []})
        self.assertEqual(saved.status_code, 200, saved.text)
        return upload, project, base

    def test_retry_analysis_checks_owner_stopped_execution_and_context(self):
        upload, project, _ = self._retry_fixture()
        api.app.state.model = Path(self.tmp.name)
        body = {'uploadId': upload, 'topic': '窗边布光', 'targetSec': 45, 'requiredKeyword': '阴天'}
        response = self.client_a.post('/api/local/analyses', headers={'Idempotency-Key': 'analysis'}, json=body)
        self.assertEqual(response.status_code, 202, response.text)
        job = response.json()['jobId']
        attempt = api.app.state.jobs.claim(kind='analyze')
        self.assertEqual(self.client_a.post(f'/api/local/jobs/{job}/cancel').status_code, 200)
        url = f'/api/local/jobs/{job}/retry'
        self.assertEqual(self.client_b.post(url, headers={'Idempotency-Key': 'retry'}, json={}).status_code, 404)
        blocked = self.client_a.post(url, headers={'Idempotency-Key': 'retry'}, json={})
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json()['detail']['code'], 'EXECUTION_NOT_STOPPED')
        self.assertTrue(api.app.state.jobs.acknowledge_stopped(job, attempt['token']))
        retry = self.client_a.post(url, headers={'Idempotency-Key': 'retry'}, json={})
        self.assertEqual(retry.status_code, 202, retry.text)
        new_id = retry.json()['jobId']
        self.assertNotEqual(new_id, job)
        self.assertEqual(self.client_a.post(url, headers={'Idempotency-Key': 'retry'}, json={}).json()['jobId'], new_id)
        self.assertEqual(self.client_a.post(url, headers={'Idempotency-Key': 'other'}, json={}).json()['jobId'], new_id)
        self.assertFalse(api.app.state.jobs.finish(job, attempt['token'], {'stale': True}))
        self.assertEqual(self.client_a.get(f'/api/local/jobs/{new_id}').json()['state'], 'QUEUED')
        self.assertEqual(self.client_b.get(f'/api/local/jobs/{new_id}').status_code, 404)
        self.assertEqual(self.client_a.delete(f"/api/local/projects/{project['id']}",
                         headers={'X-Cutflow-Confirm': 'delete'}).status_code, 202)
        self.assertEqual(self.client_a.post(url, headers={'Idempotency-Key': 'retry'}, json={}).status_code, 404)

    def test_preview_deduplicates_concurrent_requests_and_replaces_missing_artifact(self):
        _, project, base = self._retry_fixture()
        version = {'intentId': project['intentId'], 'revision': 1}
        other = self.login(self.a)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda pair: pair[0].post(base + '/previews',
                                      headers={'Idempotency-Key': pair[1]}, json=version),
                                      [(self.client_a, 'preview-a'), (other, 'preview-b')]))
        self.assertEqual([r.status_code for r in responses], [202, 202])
        self.assertEqual(responses[0].json(), responses[1].json())
        job_id = responses[0].json()['jobId']
        claim = api.app.state.jobs.claim(kind='preview')
        name = f"{job_id}-{claim['token']}.mp4"
        artifact = api.app.state.artifact_dir / name
        artifact.write_bytes(b'preview')
        self.assertTrue(api.app.state.jobs.finish(job_id, claim['token'],
                        {'projectId': project['id'], 'revision': 1, 'artifact': name, 'renderVersion': api.RENDER_VERSION}))
        self.assertTrue(api.app.state.jobs.acknowledge_stopped(job_id, claim['token']))
        reused = self.client_a.post(base + '/previews', headers={'Idempotency-Key': 'preview-c'}, json=version)
        self.assertEqual(reused.json()['jobId'], job_id)
        artifact.unlink()
        replacement = self.client_a.post(base + '/previews', headers={'Idempotency-Key': 'preview-d'}, json=version)
        self.assertEqual(replacement.status_code, 202)
        self.assertNotEqual(replacement.json()['jobId'], job_id)
        self.assertEqual(api.app.state.jobs.get(job_id, self.a)['state'], 'FAILED')

    def test_retry_preview_rejects_stale_revision_and_reuses_one_successor(self):
        _, project, base = self._retry_fixture()
        version = {'intentId': project['intentId'], 'revision': 1}
        created = self.client_a.post(base + '/previews', headers={'Idempotency-Key': 'preview'}, json=version)
        self.assertEqual(created.status_code, 202)
        job = created.json()['jobId']
        attempt = api.app.state.jobs.claim(kind='preview')
        self.assertTrue(api.app.state.jobs.fail(job, attempt['token'], 'render'))
        self.assertTrue(api.app.state.jobs.acknowledge_stopped(job, attempt['token']))
        url = f'/api/local/jobs/{job}/retry'
        other = self.login(self.a)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda pair: pair[0].post(url, headers={'Idempotency-Key': pair[1]}, json={}),
                                      [(self.client_a, 'retry-1'), (other, 'retry-2')]))
        self.assertEqual([r.status_code for r in responses], [202, 202])
        self.assertEqual(responses[0].json(), responses[1].json())
        duplicate = self.client_a.post(base + '/previews', headers={'Idempotency-Key': 'new-preview'}, json=version)
        self.assertEqual(duplicate.status_code, 202)
        self.assertEqual(duplicate.json(), responses[0].json())
        self.assertEqual(self.client_b.post(url, headers={'Idempotency-Key': 'retry-b'}, json={}).status_code, 404)
        saved = self.client_a.post(base + '/revisions', headers={'Idempotency-Key': 'second-revision'}, json={
            'intentId': project['intentId'], 'baseRevision': 1, 'firstSentenceId': 's1', 'lastSentenceId': 's1',
            'layout': 'cover', 'captionOverrides': []})
        self.assertEqual(saved.status_code, 200)
        stale = self.client_a.post(url, headers={'Idempotency-Key': 'retry-1'}, json={})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()['detail']['code'], 'REVISION_CONFLICT')

    def test_retry_export_requires_confirmation_valid_preview_and_deduplicates(self):
        _, project, base = self._retry_fixture()
        version = {'intentId': project['intentId'], 'revision': 1}
        def completed_preview(key, prior=None):
            if prior is None:
                response = self.client_a.post(base + '/previews', headers={'Idempotency-Key': key}, json=version)
                self.assertEqual(response.status_code, 202)
                job_id = response.json()['jobId']
            else:
                payload = api.app.state.jobs.retry_source(prior, self.a)['payload']
                job_id = api.app.state.jobs.create('preview', payload, key, owner_id=self.a)
            claim = api.app.state.jobs.claim(kind='preview')
            self.assertEqual(claim['id'], job_id)
            name = f"{job_id}-{claim['token']}.mp4"
            (api.app.state.artifact_dir / name).write_bytes(b'preview')
            self.assertTrue(api.app.state.jobs.finish(job_id, claim['token'],
                            {'projectId': project['id'], 'revision': 1, 'artifact': name, 'renderVersion': api.RENDER_VERSION}))
            self.assertTrue(api.app.state.jobs.acknowledge_stopped(job_id, claim['token']))
            return job_id
        preview = completed_preview('preview-one')
        response = self.client_a.post(base + '/exports', headers={'Idempotency-Key': 'export'},
                                      json={**version, 'previewJobId': preview, 'confirmed': True})
        self.assertEqual(response.status_code, 202, response.text)
        job = response.json()['jobId']
        self.assertEqual(self.client_a.post(f'/api/local/jobs/{job}/cancel').status_code, 200)
        url = f'/api/local/jobs/{job}/retry'
        self.assertEqual(self.client_a.post(url, headers={'Idempotency-Key': 'retry'}, json={}).status_code, 422)
        bad = self.client_a.post(url, headers={'Idempotency-Key': 'retry'},
                                 json={'confirmed': True, 'previewJobId': 'f' * 32})
        self.assertEqual(bad.status_code, 409)
        retry_body = {'confirmed': True, 'previewJobId': preview}
        retry = self.client_a.post(url, headers={'Idempotency-Key': 'retry'}, json=retry_body)
        self.assertEqual(retry.status_code, 202, retry.text)
        new_id = retry.json()['jobId']
        self.assertEqual(self.client_a.post(url, headers={'Idempotency-Key': 'retry'}, json=retry_body).json()['jobId'], new_id)
        duplicate = self.client_a.post(base + '/exports', headers={'Idempotency-Key': 'new-export'},
                                       json={**version, 'previewJobId': preview, 'confirmed': True})
        self.assertEqual(duplicate.json()['jobId'], new_id)
        another_preview = completed_preview('preview-two', preview)
        conflict = self.client_a.post(url, headers={'Idempotency-Key': 'retry'},
                                      json={'confirmed': True, 'previewJobId': another_preview})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()['detail']['code'], 'IDEMPOTENCY_CONFLICT')
        self.assertEqual(self.client_b.post(url, headers={'Idempotency-Key': 'retry'}, json=retry_body).status_code, 404)

    def test_legacy_export_retry_replays_then_upgrades_its_failed_successor(self):
        _, project, base = self._retry_fixture()
        version = {'intentId': project['intentId'], 'revision': 1}
        jobs = api.app.state.jobs
        def finish_preview(job_id, render_version):
            claim = jobs.claim(kind='preview')
            self.assertEqual(claim['id'], job_id)
            name = f"{job_id}-{claim['token']}.mp4"
            (api.app.state.artifact_dir / name).write_bytes(b'preview')
            self.assertTrue(jobs.finish(job_id, claim['token'], {'projectId': project['id'], 'revision': 1,
                            'artifact': name, 'renderVersion': render_version}))
            self.assertTrue(jobs.acknowledge_stopped(job_id, claim['token']))
        with patch.object(api, 'RENDER_VERSION', 'portrait-v2'):
            old_preview = self.client_a.post(base + '/previews', headers={'Idempotency-Key': 'old-preview'},
                                             json=version).json()['jobId']
            finish_preview(old_preview, 'portrait-v2')
            original = self.client_a.post(base + '/exports', headers={'Idempotency-Key': 'old-export'},
                json={**version, 'previewJobId': old_preview, 'confirmed': True}).json()['jobId']
            self.assertEqual(self.client_a.post(f'/api/local/jobs/{original}/cancel').status_code, 200)
        expected = jobs.retry_source(original, self.a)
        body = {'confirmed': True, 'previewJobId': old_preview}
        old_successor = jobs.retry(original, 'legacy-key', expected, self.a,
                                   request_context={**body, 'renderVersion': 'portrait-v2'})
        url = f'/api/local/jobs/{original}/retry'
        replay = self.client_a.post(url, headers={'Idempotency-Key': 'legacy-key'}, json=body)
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(replay.json()['jobId'], old_successor)
        self.assertEqual(self.client_b.post(url, headers={'Idempotency-Key': 'legacy-key'}, json=body).status_code, 404)
        conflict = self.client_a.post(url, headers={'Idempotency-Key': 'legacy-key'},
                                      json={'confirmed': True, 'previewJobId': 'f' * 32})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()['detail']['code'], 'IDEMPOTENCY_CONFLICT')
        rejected = self.client_a.post(url, headers={'Idempotency-Key': 'new-key'}, json=body)
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()['detail']['code'], 'PREVIEW_VERSION_MISMATCH')
        self.assertTrue(worker.run_one(jobs, artifact_dir=api.app.state.artifact_dir))
        self.assertEqual(jobs.get(old_successor, self.a)['result']['code'], 'RENDER_VERSION_MISMATCH')
        current_preview = self.client_a.post(base + '/previews', headers={'Idempotency-Key': 'current-preview'},
                                             json=version).json()['jobId']
        finish_preview(current_preview, api.RENDER_VERSION)
        retry_url = f'/api/local/jobs/{old_successor}/retry'
        current_body = {'confirmed': True, 'previewJobId': current_preview}
        other_client = self.login(self.a)
        with ThreadPoolExecutor(max_workers=2) as pool:
            repeated = list(pool.map(lambda pair: pair[0].post(url, headers={'Idempotency-Key': pair[1]},
                json=current_body), [(self.client_a, 'ancestor-a'), (other_client, 'ancestor-b')]))
        self.assertEqual([response.status_code for response in repeated], [202, 202])
        self.assertEqual([response.json()['jobId'] for response in repeated], [old_successor, old_successor])
        created = self.client_a.post(retry_url, headers={'Idempotency-Key': 'upgrade'}, json=current_body)
        self.assertEqual(created.status_code, 202, created.text)
        new_id = created.json()['jobId']
        self.assertEqual(jobs.retry_source(new_id, self.a)['payload']['renderVersion'], api.RENDER_VERSION)
        self.assertEqual(self.client_a.post(retry_url, headers={'Idempotency-Key': 'upgrade'},
                                            json=current_body).json()['jobId'], new_id)
        with patch.object(api, 'RENDER_VERSION', 'portrait-v4'):
            replay = self.client_a.post(retry_url, headers={'Idempotency-Key': 'upgrade'}, json=current_body)
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(replay.json()['jobId'], new_id)
        saved = self.client_a.post(base + '/revisions', headers={'Idempotency-Key': 'new-revision'}, json={
            'intentId': project['intentId'], 'baseRevision': 1, 'firstSentenceId': 's1', 'lastSentenceId': 's1',
            'layout': 'cover', 'captionOverrides': []})
        self.assertEqual(saved.status_code, 200)
        stale = self.client_a.post(url, headers={'Idempotency-Key': 'legacy-key'}, json=body)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()['detail']['code'], 'REVISION_CONFLICT')

    def test_legacy_successful_preview_successor_stays_historical_and_can_be_regenerated(self):
        _, project, base = self._retry_fixture()
        version = {'intentId': project['intentId'], 'revision': 1}
        jobs = api.app.state.jobs
        with patch.object(api, 'RENDER_VERSION', 'portrait-v2'):
            original = self.client_a.post(base + '/previews', headers={'Idempotency-Key': 'preview-v2'},
                                          json=version).json()['jobId']
            self.assertEqual(self.client_a.post(f'/api/local/jobs/{original}/cancel').status_code, 200)
        expected = jobs.retry_source(original, self.a)
        old_body = {'confirmed': False, 'previewJobId': None, 'renderVersion': 'portrait-v2'}
        successor = jobs.retry(original, 'old-preview-retry', expected, self.a, request_context=old_body)
        claim = jobs.claim(kind='preview')
        self.assertEqual(claim['id'], successor)
        name = f"{successor}-{claim['token']}.mp4"
        (api.app.state.artifact_dir / name).write_bytes(b'old-preview')
        self.assertTrue(jobs.finish(successor, claim['token'], {'projectId': project['id'], 'revision': 1,
                        'artifact': name, 'renderVersion': 'portrait-v2'}))
        self.assertTrue(jobs.acknowledge_stopped(successor, claim['token']))
        replay = self.client_a.post(f'/api/local/jobs/{original}/retry',
                                    headers={'Idempotency-Key': 'old-preview-retry'}, json={})
        self.assertEqual(replay.status_code, 202, replay.text)
        self.assertEqual(replay.json()['jobId'], successor)
        historical = self.client_a.get(f'/api/local/jobs/{successor}')
        self.assertFalse(historical.json()['renderVersionCompatible'])
        self.assertEqual(self.client_a.get(f'/api/local/jobs/{successor}/media').content, b'old-preview')
        invalid = self.client_a.post(base + '/exports', headers={'Idempotency-Key': 'old-confirmation'},
            json={**version, 'previewJobId': successor, 'confirmed': True})
        self.assertEqual(invalid.json()['detail']['code'], 'PREVIEW_VERSION_MISMATCH')
        current = self.client_a.post(base + '/previews', headers={'Idempotency-Key': 'new-preview'}, json=version)
        self.assertEqual(current.status_code, 202, current.text)
        self.assertNotEqual(current.json()['jobId'], successor)
        self.assertEqual(jobs.retry_source(current.json()['jobId'], self.a)['payload']['renderVersion'], api.RENDER_VERSION)
        self.assertEqual(self.client_a.get(f'/api/local/jobs/{successor}/media').content, b'old-preview')

    def test_revoked_session_and_deactivated_account_lose_access(self):
        invite = self.auth.issue_invitation(self.b)
        client = TestClient(api.app, headers={'X-Cutflow-Login': '1'})
        session = client.post('/api/local/session', json={'invitation': invite}).json()
        client.headers.update({'X-Cutflow-CSRF': session['csrfToken'], 'Origin': 'http://testserver'})
        self.assertEqual(client.get('/api/local/projects').status_code, 200)
        self.assertEqual(client.delete('/api/local/session').status_code, 204)
        self.assertEqual(client.get('/api/local/projects').status_code, 401)
        self.client_b.headers.pop('X-Cutflow-CSRF', None)
        self.assertTrue(self.auth.deactivate_account(self.b))
        self.assertEqual(self.client_b.get('/api/local/projects').status_code, 401)


if __name__ == '__main__':
    unittest.main()
