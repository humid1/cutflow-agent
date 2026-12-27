import importlib.util
import sqlite3
import subprocess
import sys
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

    def test_retry_is_idempotent_across_concurrent_requests_and_fenced_until_stopped(self):
        owner, other = 'a' * 32, 'b' * 32
        job = self.jobs.create('analyze', {'uploadId': 'c' * 32}, owner_id=owner)
        claim = self.jobs.claim()
        self.assertTrue(self.jobs.cancel(job, owner))
        expected = self.jobs.retry_source(job, owner)
        self.assertIsNone(self.jobs.retry_source(job, other))
        with self.assertRaisesRegex(ValueError, 'JOB_NOT_FOUND'):
            self.jobs.retry(job, 'key', expected, other)
        with self.assertRaisesRegex(ValueError, 'EXECUTION_NOT_STOPPED'):
            self.jobs.retry(job, 'key', expected, owner)
        self.assertFalse(self.jobs.finish(job, claim['token'], {'ok': True}))
        self.assertTrue(self.jobs.acknowledge_stopped(job, claim['token']))
        with ThreadPoolExecutor(max_workers=4) as pool:
            retries = list(pool.map(lambda key: self.jobs.retry(job, key, expected, owner), ['a', 'b', 'a', 'c']))
        self.assertEqual(len(set(retries)), 1)
        self.assertNotEqual(job, retries[0])
        self.assertEqual(self.jobs.get(retries[0], owner)['state'], 'QUEUED')
        self.assertIsNone(self.jobs.get(retries[0], other))
        self.assertEqual(self.jobs.retry(job, 'a', expected, owner), retries[0])
        with self.assertRaisesRegex(ValueError, 'INVALID_JOB'):
            self.jobs.retry(job, 'new', {'kind': 'analyze', 'payload': {}}, owner)
        other_job = self.jobs.create('analyze', {'uploadId': 'd' * 32}, owner_id=owner)
        self.assertTrue(self.jobs.cancel(other_job, owner))
        with self.assertRaisesRegex(ValueError, 'IDEMPOTENCY_CONFLICT'):
            self.jobs.retry(other_job, 'a', self.jobs.retry_source(other_job, owner), owner)
        self.assertTrue(self.jobs.cancel(retries[0], owner))
        chained = self.jobs.retry(retries[0], 'chain', self.jobs.retry_source(retries[0], owner), owner)
        self.assertNotIn(chained, (job, retries[0]))

    def test_retry_request_body_is_bound_to_idempotency_key(self):
        owner = 'a' * 32
        job = self.jobs.create('preview', {'projectId': 'c' * 32}, owner_id=owner)
        self.assertTrue(self.jobs.cancel(job, owner))
        expected = self.jobs.retry_source(job, owner)
        first = self.jobs.retry(job, 'key', expected, owner, request_context={'previewJobId': 'one'})
        self.assertEqual(self.jobs.retry(job, 'key', expected, owner, request_context={'previewJobId': 'one'}), first)
        with self.assertRaisesRegex(ValueError, 'IDEMPOTENCY_CONFLICT'):
            self.jobs.retry(job, 'key', expected, owner, request_context={'previewJobId': 'two'})
        self.assertEqual(self.jobs.retry(job, 'other-key', expected, owner,
                                         request_context={'previewJobId': 'two'}), first)
        with self.assertRaisesRegex(ValueError, 'JOB_NOT_RETRYABLE'):
            self.jobs.retry(first, 'active', self.jobs.retry_source(first, owner), owner)

    def test_replay_retry_accepts_only_known_legacy_context_and_intact_mapping(self):
        owner, other = 'a' * 32, 'b' * 32
        job = self.jobs.create('export', {'projectId': 'c' * 32}, owner_id=owner)
        self.assertTrue(self.jobs.cancel(job, owner))
        expected = self.jobs.retry_source(job, owner)
        body = {'confirmed': True, 'previewJobId': 'd' * 32}
        legacy = {**body, 'renderVersion': 'portrait-v2'}
        successor = self.jobs.retry(job, 'old-key', expected, owner, request_context=legacy)
        versions = ('portrait-v2', 'portrait-v3')
        self.assertEqual(self.jobs.replay_retry(job, 'old-key', expected, owner, body, versions), successor)
        self.assertIsNone(self.jobs.replay_retry(job, 'new-key', expected, owner, body, versions))
        self.assertIsNone(self.jobs.replay_retry(job, 'old-key', expected, other, body, versions))
        with self.assertRaisesRegex(ValueError, 'IDEMPOTENCY_CONFLICT'):
            self.jobs.replay_retry(job, 'old-key', expected, owner, {**body, 'previewJobId': 'e' * 32}, versions)
        with self.assertRaisesRegex(ValueError, 'IDEMPOTENCY_CONFLICT'):
            self.jobs.replay_retry(job, 'old-key', expected, owner, body, ('portrait-unknown',))
        with self.jobs.connect() as db:
            db.execute("UPDATE jobs SET payload=? WHERE id=?", ('{\"projectId\":\"' + 'f' * 32 + '\"}', successor))
        with self.assertRaisesRegex(ValueError, 'INVALID_JOB'):
            self.jobs.replay_retry(job, 'old-key', expected, owner, body, versions)
        with self.jobs.connect() as db:
            db.execute('DELETE FROM job_retries WHERE original_job_id=?', (job,))
        with self.assertRaisesRegex(ValueError, 'INVALID_JOB'):
            self.jobs.replay_retry(job, 'old-key', expected, owner, body, versions)

    def test_unversioned_and_v3_historical_retry_requests_can_be_replayed(self):
        body = {'confirmed': False, 'previewJobId': None}
        for version in (None, 'portrait-v3'):
            with self.subTest(version=version):
                job = self.jobs.create('preview', {'projectId': 'c' * 32})
                self.assertTrue(self.jobs.cancel(job))
                expected = self.jobs.retry_source(job)
                context = body if version is None else {**body, 'renderVersion': version}
                successor = self.jobs.retry(job, 'old-' + str(version), expected, request_context=context)
                self.assertEqual(self.jobs.replay_retry(job, 'old-' + str(version), expected,
                    request_context=body, legacy_context_versions=('portrait-v2', 'portrait-v3')), successor)

    def test_retry_is_deduplicated_across_processes(self):
        owner = 'a' * 32
        job = self.jobs.create('analyze', {'uploadId': 'c' * 32}, owner_id=owner)
        self.assertTrue(self.jobs.cancel(job, owner))
        script = (
            'import sys; from apps.api.local_jobs import LocalJobs; '
            'store=LocalJobs(sys.argv[1]); job,owner,key=sys.argv[2:]; '
            'print(store.retry(job,key,store.retry_source(job,owner),owner))'
        )
        processes = [subprocess.Popen([sys.executable, '-c', script, str(self.jobs.database), job, owner, str(key)],
                                      cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True) for key in range(4)]
        results = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=30)
            self.assertEqual(process.returncode, 0, stderr)
            results.append(stdout.strip())
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(self.jobs.get(results[0], owner)['state'], 'QUEUED')

    def test_job_trace_id_is_persisted_and_inherited_or_replaced_on_retry(self):
        job = self.jobs.create('preview', {}, trace_id='a' * 32)
        self.assertEqual(self.jobs.get(job)['traceId'], 'a' * 32)
        self.assertTrue(self.jobs.cancel(job))
        successor = self.jobs.retry(job, 'trace-retry', self.jobs.retry_source(job), trace_id='b' * 32)
        self.assertEqual(self.jobs.get(successor)['traceId'], 'b' * 32)
        with self.assertRaisesRegex(ValueError, 'INVALID_TRACE'):
            self.jobs.create('preview', {}, trace_id='bad')
        with self.assertRaisesRegex(ValueError, 'INVALID_TRACE'):
            self.jobs.retry(successor, 'bad-trace', self.jobs.retry_source(successor), trace_id='bad')

    def test_job_attempt_history_tracks_requeue_cancel_and_reap(self):
        job = self.jobs.create('preview', {})
        claim = self.jobs.claim(kind='preview')
        self.assertTrue(self.jobs.set_stage(job, claim['token'], 'render'))
        self.assertTrue(self.jobs.finish(job, claim['token'], {'ok': True}))
        first = self.jobs.get(job)['attempts']
        self.assertEqual([(item['attempt'], item['outcome'], item['stage'], item['code']) for item in first],
                         [(1, 'SUCCEEDED', 'completed', None)])
        self.assertIsNotNone(first[0]['startedAt'])
        self.assertIsNotNone(first[0]['finishedAt'])
        events = self.jobs.get(job)['stageEvents']
        self.assertEqual([(item['attempt'], item['stage']) for item in events],
                         [(1, 'starting'), (1, 'render'), (1, 'completed')])
        requeued = self.jobs.create('preview', {})
        claim = self.jobs.claim(kind='preview')
        self.assertTrue(self.jobs.fail(requeued, claim['token'], 'render', retryable=True))
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET available_at=0 WHERE id=?', (requeued,))
        second = self.jobs.claim(kind='preview')
        self.assertEqual(second['attempt'], 2)
        self.assertTrue(self.jobs.cancel(requeued))
        history = self.jobs.get(requeued)['attempts']
        self.assertEqual([(item['attempt'], item['outcome'], item['stage']) for item in history],
                         [(1, 'QUEUED', 'waiting_retry'), (2, 'CANCELLED', 'cancelled')])
        reaped = self.jobs.create('export', {})
        self.jobs.claim(kind='export')
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET lease_until=unixepoch()-1 WHERE id=?', (reaped,))
        self.assertEqual(self.jobs.reap(), 1)
        entry = self.jobs.get(reaped)['attempts'][0]
        self.assertEqual((entry['attempt'], entry['outcome'], entry['stage'], entry['code']),
                         (1, 'QUEUED', 'waiting_retry', 'lease_expired'))

    def test_job_elapsed_time_tracks_creation_and_terminal_timestamp(self):
        job = self.jobs.create('preview', {})
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET created=unixepoch()-10 WHERE id=?', (job,))
        queued = self.jobs.get(job)
        self.assertGreaterEqual(queued['elapsedSeconds'], 10)
        self.assertIsNone(queued['finishedAt'])
        claim = self.jobs.claim(kind='preview')
        self.assertTrue(self.jobs.finish(job, claim['token'], {'ok': True}))
        done = self.jobs.get(job)
        self.assertIsNotNone(done['finishedAt'])
        self.assertEqual(done['elapsedSeconds'], done['finishedAt'] - done['createdAt'])
        self.assertGreaterEqual(done['elapsedSeconds'], 10)
        # Pin both timestamps for the exact arithmetic check; finishing can
        # legitimately cross a real clock-second boundary after the update above.
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET created=1000, finished_at=1010 WHERE id=?', (job,))
        fixed = self.jobs.get(job)
        self.assertEqual((fixed['createdAt'], fixed['finishedAt'], fixed['elapsedSeconds']), (1000, 1010, 10))

    def test_retry_can_upgrade_payload_and_checks_dedupe_against_successor(self):
        owner, project = 'a' * 32, 'c' * 32
        old_payload = {'projectId': project, 'revision': 1}
        successor_payload = {**old_payload, 'renderVersion': 'v-next'}
        job = self.jobs.create('preview', old_payload, owner_id=owner)
        self.assertTrue(self.jobs.cancel(job, owner))
        expected = self.jobs.retry_source(job, owner)
        with self.assertRaisesRegex(ValueError, 'INVALID_JOB'):
            self.jobs.retry(job, 'bad', expected, owner, next_payload=[])
        successor = self.jobs.retry(job, 'key', expected, owner, next_payload=successor_payload)
        self.assertEqual(self.jobs.retry_source(successor, owner)['payload'], successor_payload)
        other = self.jobs.create('preview', old_payload, owner_id=owner)
        self.assertTrue(self.jobs.cancel(other, owner))
        dedupe = f'preview:{project}:1:v-next'
        existing = self.jobs.create('preview', successor_payload, dedupe_key=dedupe, owner_id=owner)
        self.assertEqual(self.jobs.retry(other, 'second', self.jobs.retry_source(other, owner), owner,
                                         dedupe_key=dedupe, next_payload=successor_payload), existing)

    def test_retry_export_reuses_concurrent_deduplicated_successor(self):
        owner, project = 'a' * 32, 'c' * 32
        payload = {'projectId': project, 'intentId': 'd' * 32, 'revision': 1}
        dedupe = f'export:{project}:1:portrait-v1'
        original = self.jobs.create('export', payload, dedupe_key=dedupe, owner_id=owner)
        self.assertTrue(self.jobs.cancel(original, owner))
        replacement = self.jobs.create('export', payload, dedupe_key=dedupe, owner_id=owner)
        result = self.jobs.retry(original, 'retry', self.jobs.retry_source(original, owner), owner, dedupe_key=dedupe)
        self.assertEqual(result, replacement)
        self.assertEqual(self.jobs.create('export', payload, dedupe_key=dedupe, owner_id=owner), replacement)

    def test_new_render_waits_for_cancelled_execution_to_stop(self):
        owner, project = 'a' * 32, 'c' * 32
        payload = {'projectId': project, 'intentId': 'd' * 32, 'revision': 1}
        for kind in ('preview', 'export'):
            with self.subTest(kind=kind):
                dedupe = f'{kind}:{project}:1:portrait-v1'
                original = self.jobs.create(kind, payload, 'original', dedupe, owner_id=owner)
                claim = self.jobs.claim(kind=kind)
                self.assertTrue(self.jobs.cancel(original, owner))
                self.assertEqual(self.jobs.create(kind, payload, 'original', dedupe, owner_id=owner), original)
                with self.assertRaisesRegex(ValueError, 'EXECUTION_NOT_STOPPED'):
                    self.jobs.create(kind, payload, 'replacement', dedupe, owner_id=owner)
                self.assertTrue(self.jobs.acknowledge_stopped(original, claim['token']))
                replacement = self.jobs.create(kind, payload, 'replacement', dedupe, owner_id=owner)
                self.assertNotEqual(replacement, original)

    def test_retry_waits_for_other_cancelled_deduplicated_execution(self):
        owner, project = 'a' * 32, 'c' * 32
        payload = {'projectId': project, 'intentId': 'd' * 32, 'revision': 1}
        dedupe = f'preview:{project}:1:portrait-v1'
        original = self.jobs.create('preview', payload, owner_id=owner)
        self.assertTrue(self.jobs.cancel(original, owner))
        other = self.jobs.create('preview', payload, dedupe_key=dedupe, owner_id=owner)
        claim = self.jobs.claim(kind='preview')
        self.assertTrue(self.jobs.cancel(other, owner))
        with self.assertRaisesRegex(ValueError, 'EXECUTION_NOT_STOPPED'):
            self.jobs.retry(original, 'retry', self.jobs.retry_source(original, owner), owner, dedupe_key=dedupe)
        self.assertTrue(self.jobs.acknowledge_stopped(other, claim['token']))
        retry = self.jobs.retry(original, 'retry', self.jobs.retry_source(original, owner), owner, dedupe_key=dedupe)
        self.assertNotIn(retry, (original, other))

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
        with self.assertRaisesRegex(ValueError, 'EXECUTION_NOT_STOPPED'):
            self.jobs.create('export', {}, 'new-1', 'same', reusable=lambda job: False)
        self.assertTrue(self.jobs.acknowledge_stopped(old, claim['token']))
        with ThreadPoolExecutor(max_workers=2) as pool:
            replacements = list(pool.map(lambda key: self.jobs.create('export', {}, key, 'same',
                                                                       reusable=lambda job: False), ['new-1', 'new-2']))
        self.assertEqual(replacements[0], replacements[1])
        self.assertNotEqual(old, replacements[0])
        self.assertEqual(self.jobs.get(old)['result']['stage'], 'artifact_missing')
        self.assertEqual(self.jobs.create('export', {}, 'original', 'same', reusable=lambda job: False), old)

    def test_retry_preserves_unusable_history_and_waits_for_execution_exit(self):
        original = self.jobs.create('preview', {'version': 3})
        self.assertTrue(self.jobs.cancel(original))
        historical = self.jobs.create('preview', {'version': 3}, dedupe_key='same')
        claim = self.jobs.claim(kind='preview')
        self.assertEqual(claim['id'], historical)
        self.assertTrue(self.jobs.finish(historical, claim['token'], {'version': 2, 'artifact': 'old'}))
        options = {'dedupe_key': 'same', 'reusable': lambda job: False,
                   'preserve_unusable': lambda job: job['result']['version'] == 2}
        expected = self.jobs.retry_source(original)
        with self.assertRaisesRegex(ValueError, 'EXECUTION_NOT_STOPPED'):
            self.jobs.retry(original, 'retry', expected, **options)
        self.assertTrue(self.jobs.acknowledge_stopped(historical, claim['token']))
        successor = self.jobs.retry(original, 'retry', expected, **options)
        self.assertNotIn(successor, (original, historical))
        self.assertEqual(self.jobs.get(historical)['result'], {'version': 2, 'artifact': 'old'})
        self.assertEqual(self.jobs.get(historical)['state'], 'SUCCEEDED')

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
