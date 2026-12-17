import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path

from unittest.mock import patch

from fastapi.testclient import TestClient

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

    def test_session_status_and_csrf_cookie(self):
        client = TestClient(api.app, headers={'X-Cutflow-Login': '1'})
        self.assertEqual(client.get('/api/local/session').json(), {'authRequired': True, 'authenticated': False})
        invite = self.auth.issue_invitation(self.a)
        response = client.post('/api/local/session', json={'invitation': invite})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.get('/api/local/session').json(), {'authRequired': True, 'authenticated': True})
        cookies = response.headers.get_list('set-cookie')
        session_cookie = next(c for c in cookies if c.startswith('cutflow_session='))
        csrf_cookie = next(c for c in cookies if c.startswith('cutflow_csrf='))
        self.assertIn('HttpOnly', session_cookie)
        self.assertIn('SameSite=strict', session_cookie)
        self.assertNotIn('HttpOnly', csrf_cookie)
        self.assertIn('SameSite=strict', csrf_cookie)
        self.assertIn('csrfToken', response.json())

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
        for _ in range(10):
            self.assertEqual(client.post('/api/local/session', json={'invitation': 'bad'}).status_code, 401)
        blocked = client.post('/api/local/session', json={'invitation': invite})
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json()['detail']['code'], 'LOGIN_RATE_LIMITED')
        self.assertGreater(int(blocked.headers['Retry-After']), 0)
        self.assertNotIn('cutflow_session', client.cookies)
        with self.auth.connect() as db:
            db.execute('UPDATE login_failure_window SET started_at=unixepoch()-300')
        self.assertEqual(client.post('/api/local/session', json={'invitation': invite}).status_code, 200)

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
        self.assertEqual(self.client_a.get(f'/api/local/uploads/{upload}').status_code, 200)
        self.assertEqual(self.client_a.get(f'/api/local/uploads/{upload}/media').status_code, 200)
        self.assertEqual(self.client_a.get('/api/local/projects').json()['projects'][0]['id'], project_id)
        self.assertEqual(self.client_b.get('/api/local/projects').json()['projects'], [])
        self.assertEqual(self.client_a.get(f'/api/local/projects/{project_id}').status_code, 200)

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
