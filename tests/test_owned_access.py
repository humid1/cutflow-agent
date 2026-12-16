import hashlib
import tempfile
import unittest
from pathlib import Path

from apps.api.local_jobs import LocalJobs
from apps.api.local_revisions import Conflict, LocalRevisions
from apps.api.local_uploads import LocalUploads, UploadError


class OwnedAccessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.projects = LocalRevisions(root / 'projects.sqlite')
        self.uploads = LocalUploads(root / 'uploads')
        self.jobs = LocalJobs(root / 'jobs.sqlite')
        self.a, self.b = 'a' * 32, 'b' * 32

    def project(self, owner):
        return self.projects.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天'}],
                                    [{'id': 'c1', 'startMs': 0, 'endMs': 1000, 'text': '阴天'}],
                                    45000, '阴天', upload_id='c' * 32, owner_id=owner)

    def test_projects_scope_reads_writes_callbacks_and_receipts(self):
        a, b, legacy = self.project(self.a), self.project(self.b), self.project(None)
        self.projects.save(a['id'], a['intentId'], 0, 's1', 's1', [], 'contain', owner_id=self.a)
        self.assertEqual([p['id'] for p in self.projects.list_projects(owner_id=self.a)['projects']], [a['id']])
        self.assertIsNone(self.projects.get_project(a['id'], owner_id=self.b))
        self.assertIsNone(self.projects.get(a['id'], 1, owner_id=self.b))
        self.assertIsNone(self.projects.list_revisions(a['id'], owner_id=self.b))
        self.assertFalse(self.projects.project_active(a['id'], owner_id=self.b))
        self.assertIsNone(self.projects.get_project(legacy['id'], owner_id=self.a))
        for pid in (a['id'], 'f' * 32):
            with self.assertRaisesRegex(Conflict, '^PROJECT_NOT_FOUND$'):
                self.projects.save(pid, a['intentId'], 1, 's1', 's1', [], 'contain', owner_id=self.b)
            with self.assertRaisesRegex(Conflict, '^PROJECT_NOT_FOUND$'):
                self.projects.change_intent(pid, a['intentId'], '阴天', owner_id=self.b)
            with self.assertRaisesRegex(Conflict, '^REVISION_NOT_FOUND$'):
                self.projects.restore(pid, a['intentId'], 1, 1, owner_id=self.b)
        calls = []
        with self.assertRaisesRegex(Conflict, '^PROJECT_NOT_FOUND$'):
            self.projects.with_current_revision(a['id'], a['intentId'], 1, lambda *x: calls.append(x), owner_id=self.b)
        self.assertEqual(calls, [])
        self.assertFalse(self.projects.begin_deletion(a['id'], owner_id=self.b))
        self.assertTrue(self.projects.project_active(a['id'], owner_id=self.a))
        self.assertTrue(self.projects.begin_deletion(a['id'], owner_id=self.a))
        self.assertTrue(self.projects.begin_deletion(b['id'], owner_id=self.b))
        self.assertEqual([r['id'] for r in self.projects.deletion_receipts(owner_id=self.a)['deletions']], [a['id']])
        self.assertEqual(len(self.projects.deletion_receipts()['deletions']), 2)

    def test_upload_scope_before_mutation_or_callback(self):
        data = b'video'
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=self.a)
        calls = []
        for uid in (upload, 'f' * 32):
            for operation in (lambda: self.uploads.status(uid, owner_id=self.b),
                              lambda: self.uploads.append(uid, 0, data, owner_id=self.b),
                              lambda: self.uploads.finish(uid, lambda p: calls.append(p), owner_id=self.b),
                              lambda: self.uploads.completed_path(uid, owner_id=self.b)):
                with self.assertRaisesRegex(UploadError, '^NOT_FOUND$'):
                    operation()
            self.assertFalse(self.uploads.discard(uid, owner_id=self.b))
        self.assertEqual(calls, [])
        self.assertEqual(self.uploads.status(upload, owner_id=self.a)['offset'], 0)
        self.uploads.append(upload, 0, data, owner_id=self.a)
        self.assertEqual(self.uploads.finish(upload, owner_id=self.a).read_bytes(), data)
        self.assertEqual(self.uploads.completed_path(upload, owner_id=self.a).read_bytes(), data)
        with self.assertRaisesRegex(UploadError, '^NOT_FOUND$'):
            self.uploads.finish(upload, lambda p: calls.append(p), owner_id=self.b)
        self.assertEqual(calls, [])

    def test_jobs_scope_and_cancel(self):
        payload = {'projectId': 'c' * 32, 'intentId': 'd' * 32, 'revision': 1}
        a = self.jobs.create('preview', payload, owner_id=self.a)
        b = self.jobs.create('preview', payload, owner_id=self.b)
        legacy = self.jobs.create('preview', payload)
        self.assertEqual(self.jobs.latest_revision_jobs(payload['projectId'], payload['intentId'], 1, owner_id=self.a), {'preview': a})
        self.assertEqual(self.jobs.latest_revision_jobs(payload['projectId'], payload['intentId'], 1, owner_id=self.b), {'preview': b})
        self.assertEqual(self.jobs.latest_revision_jobs(payload['projectId'], payload['intentId'], 1), {'preview': legacy})
        self.assertIsNone(self.jobs.get(a, owner_id=self.b))
        self.assertIsNone(self.jobs.access_scope(a, owner_id=self.b))
        self.assertFalse(self.jobs.cancel(a, owner_id=self.b))
        self.assertEqual(self.jobs.get(a, owner_id=self.a)['state'], 'QUEUED')
        self.assertTrue(self.jobs.cancel(a, owner_id=self.a))
        self.assertEqual(self.jobs.get(a, owner_id=self.a)['state'], 'CANCELLED')
        self.assertEqual(self.jobs.get(b, owner_id=self.b)['state'], 'QUEUED')

    def test_invalid_owner_rejected(self):
        for call in (lambda: self.projects.list_projects(owner_id='bad'),
                     lambda: self.uploads.status('f' * 32, owner_id='bad'),
                     lambda: self.jobs.get('f' * 32, owner_id='bad')):
            with self.assertRaisesRegex(ValueError, 'Invalid owner'):
                call()
