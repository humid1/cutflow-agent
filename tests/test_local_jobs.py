import importlib.util
import sqlite3
from contextlib import closing
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

spec = importlib.util.spec_from_file_location('local_jobs', Path(__file__).resolve().parents[1] / 'apps/api/local_jobs.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class LocalJobsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs = module.LocalJobs(Path(self.tmp.name) / 'jobs.sqlite')

    def test_concurrent_claim_and_reopen(self):
        job_id = self.jobs.create('analyze', {'assetId': 'a1'})
        with ThreadPoolExecutor(max_workers=2) as pool:
            claimed = list(pool.map(lambda _: self.jobs.claim(), range(2)))
        claims = [c for c in claimed if c]
        self.assertEqual(len(claims), 1)
        self.assertTrue(self.jobs.finish(job_id, claims[0]['token'], {'ok': True}))
        reopened = module.LocalJobs(self.jobs.database)
        self.assertEqual(reopened.get(job_id)['result'], {'ok': True})

    def test_missing_deduplicated_artifact_creates_one_replacement(self):
        old = self.jobs.create('export', {}, 'original', 'same')
        claim = self.jobs.claim()
        self.jobs.finish(old, claim['token'], {'artifact': 'missing'})
        with ThreadPoolExecutor(max_workers=2) as pool:
            replacements = list(pool.map(lambda key: self.jobs.create('export', {}, key, 'same',
                                                                       reusable=lambda job: False), ['new-1', 'new-2']))
        self.assertEqual(replacements[0], replacements[1])
        self.assertNotEqual(old, replacements[0])
        self.assertEqual(self.jobs.get(old)['result']['stage'], 'artifact_missing')
        self.assertEqual(self.jobs.create('export', {}, 'original', 'same', reusable=lambda job: False), old)

    def test_expired_lease_cannot_renew_or_commit(self):
        job_id = self.jobs.create('preview', {})
        first = self.jobs.claim()
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET lease_until=unixepoch()-1 WHERE id=?', (job_id,))
        self.assertFalse(self.jobs.renew(job_id, first['token']))
        self.assertFalse(self.jobs.finish(job_id, first['token'], {'old': True}))
        self.assertIsNone(self.jobs.claim())
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET available_at=0 WHERE id=?', (job_id,))
        second = self.jobs.claim()
        self.assertNotEqual(first['token'], second['token'])
        self.assertEqual(second['attempt'], 2)
        self.assertTrue(self.jobs.finish(job_id, second['token'], {'new': True}))
        self.assertEqual(self.jobs.get(job_id)['result'], {'new': True})

    def test_cancel_fences_worker(self):
        job_id = self.jobs.create('export', {})
        claim = self.jobs.claim()
        self.assertTrue(self.jobs.cancel(job_id))
        self.assertFalse(self.jobs.finish(job_id, claim['token'], {}))
        self.assertEqual(self.jobs.get(job_id)['state'], 'CANCELLED')

    def test_stage_updates_are_scoped_to_active_lease_and_job_type(self):
        job_id = self.jobs.create('analyze', {})
        self.assertEqual(self.jobs.get(job_id)['stage'], 'queued')
        claim = self.jobs.claim()
        self.assertEqual(self.jobs.get(job_id)['stage'], 'starting')
        self.assertTrue(self.jobs.set_stage(job_id, claim['token'], 'transcribe'))
        self.assertEqual(self.jobs.get(job_id)['stage'], 'transcribe')
        self.assertFalse(self.jobs.set_stage(job_id, claim['token'], 'render'))
        self.assertFalse(self.jobs.set_stage(job_id, 'wrong-token', 'select'))
        self.assertTrue(self.jobs.cancel(job_id))
        self.assertFalse(self.jobs.set_stage(job_id, claim['token'], 'select'))
        self.assertEqual(self.jobs.get(job_id)['stage'], 'cancelled')

    def test_expired_lease_cannot_update_stage(self):
        job_id = self.jobs.create('preview', {})
        claim = self.jobs.claim()
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET lease_until=unixepoch()-1 WHERE id=?', (job_id,))
        self.assertFalse(self.jobs.set_stage(job_id, claim['token'], 'render'))
        self.jobs.reap()
        self.assertEqual(self.jobs.get(job_id)['stage'], 'waiting_retry')

    def test_legacy_database_gets_stages_from_existing_states(self):
        path = Path(self.tmp.name) / 'legacy.sqlite'
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE jobs (id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, '
                       'state TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0, token TEXT, lease_until INTEGER, '
                       'result TEXT, created INTEGER NOT NULL DEFAULT (unixepoch()))')
            db.executemany('INSERT INTO jobs(id,kind,payload,state) VALUES (?, ?, ?, ?)',
                           [(state, 'preview', '{}', state) for state in ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED')])
        migrated = module.LocalJobs(path)
        self.assertEqual([migrated.get(state)['stage'] for state in ('QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED')],
                         ['queued', 'starting', 'completed', 'failed', 'cancelled'])

    def test_retry_backoff_and_attempt_limit(self):
        job_id = self.jobs.create('analyze', {})
        for attempt in range(1, 4):
            claim = self.jobs.claim()
            self.assertEqual(claim['attempt'], attempt)
            self.assertTrue(self.jobs.fail(job_id, claim['token'], 'transcribe', retryable=True))
            self.assertIsNone(self.jobs.claim())
            self.assertEqual(self.jobs.get(job_id)['state'], 'FAILED' if attempt == 3 else 'QUEUED')
            with self.jobs.connect() as db:
                if attempt < 3:
                    delay = db.execute('SELECT available_at-unixepoch() AS delay FROM jobs WHERE id=?', (job_id,)).fetchone()['delay']
                    expected = 10 if attempt == 1 else 60
                    self.assertGreaterEqual(delay, expected - 2)
                    self.assertLessEqual(delay, expected)
                    db.execute('UPDATE jobs SET available_at=0 WHERE id=?', (job_id,))

    def test_independent_reaper_is_idempotent_and_cancel_wins(self):
        job = self.jobs.create('analyze', {})
        claim = self.jobs.claim()
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET lease_until=unixepoch()-1 WHERE id=?', (job,))
        self.assertEqual(self.jobs.reap(), 1)
        self.assertEqual(self.jobs.reap(), 0)
        self.assertEqual(self.jobs.get(job)['state'], 'QUEUED')
        self.assertFalse(self.jobs.finish(job, claim['token'], {}))
        self.assertTrue(self.jobs.cancel(job))
        self.assertEqual(self.jobs.reap(), 0)
        self.assertEqual(self.jobs.get(job)['state'], 'CANCELLED')

    def test_reaper_and_cancellation_race(self):
        job = self.jobs.create('analyze', {})
        self.jobs.claim()
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET lease_until=unixepoch()-1 WHERE id=?', (job,))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(self.jobs.reap), pool.submit(self.jobs.cancel, job)]
            for result in results:
                result.result()
        self.assertEqual(self.jobs.get(job)['state'], 'CANCELLED')
        self.assertIsNone(self.jobs.claim())
