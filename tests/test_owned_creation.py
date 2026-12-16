import hashlib
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/api'))
from auth_store import AuthStore
from local_jobs import LocalJobs
from local_revisions import LocalRevisions
from local_uploads import LocalUploads, UploadError


class OwnedCreationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.auth = AuthStore(root / 'auth.sqlite')
        self.first, self.second = self.auth.create_account(), self.auth.create_account()
        self.projects = LocalRevisions(root / 'projects.sqlite')
        self.uploads = LocalUploads(root / 'uploads')
        self.jobs = LocalJobs(root / 'jobs.sqlite')
        self.sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原文'}]
        self.data = b'private media'
        self.digest = hashlib.sha256(self.data).hexdigest()

    def test_projects_are_owned_and_request_keys_are_scoped(self):
        def create(owner):
            return self.projects.create(self.sentences, [], 45000, '', request_key='same-key', owner_id=owner)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(create, (self.first, self.second)))
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(create(self.first), first)
        with self.projects.connect() as db:
            scoped = db.execute('SELECT typeof(request_key), request_key FROM project_requests WHERE project_id=?', (first['id'],)).fetchone()
        self.assertEqual(scoped[0], 'blob')
        self.assertNotIn(b'same-key', scoped[1])
        self.assertTrue(self.projects.owned_by(first['id'], self.first))
        self.assertFalse(self.projects.owned_by(first['id'], self.second))
        legacy = self.projects.create(self.sentences, [], 45000, '', request_key='same-key')
        self.assertNotIn(legacy['id'], (first['id'], second['id']))
        self.assertFalse(self.projects.owned_by(legacy['id'], self.first))
        self.assertNotIn('ownerId', self.projects.get_project(first['id']))
        self.assertTrue(self.projects.begin_deletion(first['id']))
        self.assertTrue(self.projects.scrub_project_data(first['id']))
        with self.assertRaisesRegex(ValueError, 'IDEMPOTENCY_EXPIRED'):
            create(self.first)
        self.assertEqual(create(self.second), second)

    def test_uploads_are_owned_and_idempotency_is_scoped(self):
        first = self.uploads.create(len(self.data), self.digest, 'same-key', owner_id=self.first)
        second = self.uploads.create(len(self.data), self.digest, 'same-key', owner_id=self.second)
        legacy = self.uploads.create(len(self.data), self.digest, 'same-key')
        self.assertEqual(len({first, second, legacy}), 3)
        self.assertEqual(self.uploads.create(len(self.data), self.digest, 'same-key', owner_id=self.first), first)
        self.assertTrue(self.uploads.owned_by(first, self.first))
        self.assertFalse(self.uploads.owned_by(first, self.second))
        self.assertFalse(self.uploads.owned_by(legacy, self.first))
        self.assertNotIn('ownerId', self.uploads.status(first))
        self.uploads.append(first, 0, self.data)
        self.uploads.finish(first)
        self.assertTrue(self.uploads.erase_retired(first))
        with self.assertRaisesRegex(UploadError, 'UPLOAD_CLOSED'):
            self.uploads.create(len(self.data), self.digest, 'same-key', owner_id=self.first)
        self.assertEqual(self.uploads.create(len(self.data), self.digest, 'same-key', owner_id=self.second), second)

    def test_jobs_scope_request_and_deduplication_keys(self):
        def create(owner):
            return self.jobs.create('export', {'document': 'same'}, request_key='same-key',
                                    dedupe_key='same-dedupe', owner_id=owner)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(create, (self.first, self.second)))
        legacy = self.jobs.create('export', {'document': 'same'}, 'same-key', 'same-dedupe')
        self.assertEqual(len({first, second, legacy}), 3)
        self.assertEqual(create(self.first), first)
        self.assertEqual(self.jobs.create('export', {'document': 'same'}, 'other-key', 'same-dedupe', owner_id=self.first), first)
        self.assertTrue(self.jobs.owned_by(first, self.first))
        self.assertFalse(self.jobs.owned_by(first, self.second))
        self.assertFalse(self.jobs.owned_by(legacy, self.first))
        self.assertNotIn('ownerId', self.jobs.get(first))
        claim = self.jobs.claim(kind='export')
        self.assertIn(claim.get('ownerId'), (self.first, self.second))
        with self.assertRaisesRegex(ValueError, 'IDEMPOTENCY_CONFLICT'):
            self.jobs.create('export', {'document': 'changed'}, 'same-key', owner_id=self.first)

    def test_invalid_owner_and_reserved_key_cannot_create_records(self):
        with self.assertRaises(ValueError):
            self.projects.create(self.sentences, [], 45000, '', owner_id='invalid')
        with self.assertRaises(UploadError):
            self.uploads.create(len(self.data), self.digest, owner_id='invalid')
        with self.assertRaises(ValueError):
            self.jobs.create('analyze', {}, owner_id='invalid')
        with self.assertRaises(ValueError):
            self.jobs.create('analyze', {}, request_key='\x00cutflow-owned:fake')
        self.assertFalse(self.projects.owned_by([], self.first))
        self.assertFalse(self.uploads.owned_by([], self.first))
        self.assertFalse(self.jobs.owned_by([], self.first))

    def test_owned_job_request_keys_include_kind_and_project_route(self):
        one, two = '1' * 32, '2' * 32
        p1 = self.jobs.create('preview', {'projectId': one, 'revision': 1}, 'shared-key', owner_id=self.first)
        p2 = self.jobs.create('preview', {'projectId': two, 'revision': 1}, 'shared-key', owner_id=self.first)
        export = self.jobs.create('export', {'projectId': one, 'revision': 1}, 'shared-key', owner_id=self.first)
        self.assertEqual(len({p1, p2, export}), 3)
        self.assertEqual(self.jobs.create('preview', {'projectId': one, 'revision': 1}, 'shared-key', owner_id=self.first), p1)
        with self.assertRaisesRegex(ValueError, 'IDEMPOTENCY_CONFLICT'):
            self.jobs.create('preview', {'projectId': one, 'revision': 2}, 'shared-key', owner_id=self.first)

    def test_corrupt_idempotency_bindings_do_not_reveal_other_owners(self):
        p1 = self.projects.create(self.sentences, [], 45000, '', 'key', owner_id=self.first)
        p2 = self.projects.create(self.sentences, [], 45000, '', 'key', owner_id=self.second)
        with self.projects.connect() as db:
            db.execute('UPDATE project_requests SET project_id=? WHERE project_id=?', (p2['id'], p1['id']))
        with self.assertRaisesRegex(ValueError, 'IDEMPOTENCY_CONFLICT'):
            self.projects.create(self.sentences, [], 45000, '', 'key', owner_id=self.first)
        u1 = self.uploads.create(len(self.data), self.digest, 'key', owner_id=self.first)
        u2 = self.uploads.create(len(self.data), self.digest, 'key', owner_id=self.second)
        with self.uploads.connect() as db:
            db.execute('UPDATE upload_requests SET upload_id=? WHERE upload_id=?', (u2, u1))
        with self.assertRaisesRegex(UploadError, 'IDEMPOTENCY_CONFLICT'):
            self.uploads.create(len(self.data), self.digest, 'key', owner_id=self.first)
        j1 = self.jobs.create('analyze', {}, 'key', owner_id=self.first)
        j2 = self.jobs.create('analyze', {}, 'key', owner_id=self.second)
        with self.jobs.connect() as db:
            db.execute('UPDATE job_requests SET job_id=? WHERE job_id=?', (j2, j1))
        with self.assertRaisesRegex(ValueError, 'IDEMPOTENCY_CONFLICT'):
            self.jobs.create('analyze', {}, 'key', owner_id=self.first)

    def test_failed_request_insert_rolls_back_resource_and_owner(self):
        cases = [
            (self.projects, 'projects', 'project_requests', lambda: self.projects.create(self.sentences, [], 45000, '', 'key', owner_id=self.first)),
            (self.uploads, 'uploads', 'upload_requests', lambda: self.uploads.create(len(self.data), self.digest, 'key', owner_id=self.first)),
            (self.jobs, 'jobs', 'job_requests', lambda: self.jobs.create('analyze', {}, 'key', owner_id=self.first)),
        ]
        for store, resources, requests, create in cases:
            with self.subTest(table=resources):
                with store.connect() as db:
                    db.execute(f"CREATE TRIGGER fail_request BEFORE INSERT ON {requests} BEGIN SELECT RAISE(ABORT, 'test failure'); END")
                with self.assertRaises(sqlite3.IntegrityError):
                    create()
                with store.connect() as db:
                    self.assertEqual(db.execute(f'SELECT count(*) FROM {resources}').fetchone()[0], 0)
                    self.assertEqual(db.execute(f'SELECT count(*) FROM {requests}').fetchone()[0], 0)

    def test_legacy_deletion_receipts_remain_valid_after_migration(self):
        legacy_hash = hashlib.sha256(b'old-key').hexdigest()
        with self.projects.connect() as db:
            db.execute('INSERT INTO deleted_project_request_keys VALUES (?, unixepoch())', (legacy_hash,))
        with self.uploads.connect() as db:
            db.execute('INSERT INTO retired_upload_request_keys VALUES (?, unixepoch())', (legacy_hash,))
        with self.assertRaisesRegex(ValueError, 'IDEMPOTENCY_EXPIRED'):
            self.projects.create(self.sentences, [], 45000, '', request_key='old-key')
        with self.assertRaisesRegex(UploadError, 'UPLOAD_CLOSED'):
            self.uploads.create(len(self.data), self.digest, request_key='old-key')
        self.assertTrue(self.projects.create(self.sentences, [], 45000, '', request_key='old-key', owner_id=self.first))
        self.assertTrue(self.uploads.create(len(self.data), self.digest, request_key='old-key', owner_id=self.first))
