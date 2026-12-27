import sys
import hashlib
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from contextlib import closing
from unittest.mock import patch
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/api'))
sys.path.insert(0, str(ROOT / 'workers/media'))
from local_jobs import LocalJobs
from local_revisions import LocalRevisions, REQUEST_KEY_RETENTION_SECONDS as PROJECT_KEY_RETENTION
from local_uploads import LocalUploads, UploadError, REQUEST_KEY_RETENTION_SECONDS as UPLOAD_KEY_RETENTION
from instance_identity import bind, components
from project_cleanup import cleanup_project_jobs, scrub_pending_project
from artifact_cleanup import cleanup_artifacts
import local_worker


class ProjectCleanupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.artifacts = self.root / 'artifacts'
        self.artifacts.mkdir()
        self.jobs = LocalJobs(self.root / 'jobs.sqlite')
        self.revisions = LocalRevisions(self.root / 'projects.sqlite')
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}]
        self.project = self.revisions.create(sentences, [], 45000, '', upload_id='shared')
        self.other = self.revisions.create(sentences, [], 45000, '', upload_id='shared')

    def completed(self, project_id):
        job = self.jobs.create('preview', {'projectId': project_id, 'document': {'private': '字幕'}},
                               request_key='key-' + project_id, dedupe_key='dedupe-' + project_id)
        claim = self.jobs.claim(kind='preview')
        name = f"{job}-{claim['token']}.mp4"
        path = self.artifacts / name
        path.write_bytes(b'video')
        self.assertTrue(self.jobs.finish(job, claim['token'], {'artifact': name, 'projectId': project_id}))
        self.assertTrue(self.jobs.acknowledge_stopped(job, claim['token']))
        return job, path

    def cleanup(self):
        return cleanup_project_jobs(self.revisions, self.jobs, self.project['id'], self.artifacts)

    def test_waits_for_worker_then_removes_project_jobs_only(self):
        project_id = self.project['id']
        completed, output = self.completed(project_id)
        other, other_output = self.completed(self.other['id'])
        running = self.jobs.create('preview', {'projectId': project_id, 'document': {'private': '原文'}})
        claim = self.jobs.claim(kind='preview')
        self.assertEqual(claim['id'], running)
        self.assertFalse(self.cleanup())  # Active projects are never cleaned.
        self.revisions.begin_deletion(project_id)
        self.assertFalse(self.cleanup())
        self.assertEqual(self.jobs.get(running)['state'], 'CANCELLED')
        self.assertFalse(self.jobs.finish(running, claim['token'], {}))
        self.assertTrue(output.exists())
        running_file = self.artifacts / f"{running}-{claim['token']}.mp4"
        running_file.write_bytes(b'late writer')
        cleanup_artifacts(self.jobs, self.artifacts)
        self.assertTrue(running_file.exists())
        self.assertTrue(self.jobs.acknowledge_stopped(running, claim['token']))
        self.assertTrue(self.cleanup())
        self.assertFalse(output.exists())
        self.assertFalse(running_file.exists())
        self.assertIsNone(self.jobs.get(completed))
        self.assertIsNone(self.jobs.get(running))
        self.assertTrue(other_output.exists())
        self.assertIsNotNone(self.jobs.get(other))
        self.assertFalse(self.revisions.upload_retiring('shared'))
        self.assertTrue(self.revisions.project_deleting(project_id))
        with self.jobs.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM job_attempts WHERE job_id IN (?, ?)',
                                        (completed, running)).fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM job_stage_events WHERE job_id IN (?, ?)',
                                        (completed, running)).fetchone()[0], 0)
        self.assertTrue(self.cleanup())

    def test_project_cleanup_removes_retry_relationships(self):
        job = self.jobs.create('preview', {'projectId': self.project['id']})
        self.assertTrue(self.jobs.cancel(job))
        retry = self.jobs.retry(job, 'retry', self.jobs.retry_source(job))
        self.assertNotEqual(job, retry)
        self.revisions.begin_deletion(self.project['id'])
        self.assertTrue(self.cleanup())
        self.assertIsNone(self.jobs.get(job))
        self.assertIsNone(self.jobs.get(retry))
        with self.jobs.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM job_retries').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM job_retry_requests').fetchone()[0], 0)

    def test_multiple_attempts_must_all_acknowledge_even_after_lease_expiry(self):
        job = self.jobs.create('preview', {'projectId': self.project['id']})
        first = self.jobs.claim()
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET lease_until=unixepoch()-1 WHERE id=?', (job,))
        self.jobs.reap()
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET available_at=0 WHERE id=?', (job,))
        second = self.jobs.claim()
        self.revisions.begin_deletion(self.project['id'])
        self.assertFalse(self.cleanup())
        self.jobs.acknowledge_stopped(job, second['token'])
        self.assertFalse(self.cleanup())
        self.assertIsNotNone(self.jobs.get(job))
        self.jobs.acknowledge_stopped(job, first['token'])
        self.assertTrue(self.cleanup())
        self.assertIsNone(self.jobs.get(job))

    def test_unremovable_or_ambiguous_artifacts_are_retried(self):
        job, output = self.completed(self.project['id'])
        self.revisions.begin_deletion(self.project['id'])
        original = Path.unlink
        def locked(path, *args, **kwargs):
            if path.resolve() == output.resolve():
                raise PermissionError('locked')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'unlink', locked), self.assertLogs(level='WARNING'):
            self.assertFalse(self.cleanup())
        self.assertIsNotNone(self.jobs.get(job))
        self.assertTrue(output.exists())
        self.assertTrue(self.cleanup())
        self.assertIsNone(self.jobs.get(job))
        self.assertFalse(output.exists())

    def test_conflicting_project_metadata_fails_closed_before_cancelling(self):
        job = self.jobs.create('preview', {'projectId': self.other['id']})
        claim = self.jobs.claim()
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET result=? WHERE id=?', ('{"projectId":"' + self.project['id'] + '"}', job))
        self.revisions.begin_deletion(self.project['id'])
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            self.cleanup()
        self.assertEqual(self.jobs.get(job)['state'], 'RUNNING')
        self.assertTrue(self.jobs.renew(job, claim['token']))

    def test_foreign_project_job_is_not_cancelled_or_removed(self):
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}],
                                        [], 45000, '', owner_id='a' * 32)
        job = self.jobs.create('preview', {'projectId': project['id']}, owner_id='b' * 32)
        claim = self.jobs.claim(kind='preview')
        self.assertTrue(self.revisions.begin_deletion(project['id'], owner_id='a' * 32))
        with self.assertRaisesRegex(ValueError, 'Ambiguous project job'):
            cleanup_project_jobs(self.revisions, self.jobs, project['id'], self.artifacts)
        self.assertEqual(self.jobs.get(job, 'b' * 32)['state'], 'RUNNING')
        self.assertTrue(self.jobs.renew(job, claim['token']))

    def test_running_worker_acknowledges_stop_before_cleanup(self):
        job = self.jobs.create('preview', {'projectId': self.project['id'], 'source': 'input',
                                           'document': {}, 'revision': 1,
                                           'renderVersion': local_worker.RENDER_VERSION})
        started = threading.Event()
        def render(source, output, document, quality, on_stage=None, attempt_id=None, check_cancel=None):
            on_stage('render')
            output.write_bytes(b'partial')
            started.set()
            while True:
                check_cancel()
                time.sleep(0.01)
        with patch.object(local_worker, 'render_verified', side_effect=render):
            worker = threading.Thread(target=local_worker.run_one, args=(self.jobs,),
                                      kwargs={'lease_seconds': 3, 'heartbeat_seconds': 0.05, 'artifact_dir': self.artifacts})
            worker.start()
            try:
                self.assertTrue(started.wait(5))
                self.revisions.begin_deletion(self.project['id'])
                self.assertFalse(self.cleanup())
            finally:
                self.jobs.cancel(job)
                worker.join(5)
        self.assertFalse(worker.is_alive())
        with self.jobs.connect() as db:
            execution = db.execute('SELECT stopped_at FROM job_executions WHERE job_id=?', (job,)).fetchone()
        self.assertIsNotNone(execution['stopped_at'])
        self.assertTrue(self.cleanup())
        self.assertIsNone(self.jobs.get(job))
        self.assertEqual(list(self.artifacts.iterdir()), [])

    def test_operator_confirmation_after_lease_expiry_unblocks_cleanup(self):
        job = self.jobs.create('preview', {'projectId': self.project['id']})
        claim = self.jobs.claim(kind='preview')
        with self.assertRaisesRegex(ValueError, 'EXECUTION_ACTIVE'):
            self.jobs.confirm_execution_stopped(job, claim['token'])
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET lease_until=unixepoch()-1 WHERE id=?', (job,))
        self.revisions.begin_deletion(self.project['id'])
        self.assertFalse(self.cleanup())
        listed = self.jobs.unconfirmed_executions()
        self.assertEqual([(row['jobId'], row['token']) for row in listed], [(job, claim['token'])])
        self.assertTrue(self.jobs.confirm_execution_stopped(job, claim['token']))
        self.assertFalse(self.jobs.confirm_execution_stopped(job, claim['token']))
        with self.jobs.connect() as db:
            row = db.execute('SELECT stopped_at, stop_source FROM job_executions WHERE job_id=?', (job,)).fetchone()
            self.assertIsNotNone(row['stopped_at'])
            self.assertEqual(row['stop_source'], 'operator')
        self.assertTrue(self.cleanup())
        self.assertIsNone(self.jobs.get(job))

    def test_failed_child_termination_does_not_acknowledge_execution(self):
        job = self.jobs.create('preview', {'projectId': self.project['id'], 'source': 'input',
                                           'document': {}, 'revision': 1,
                                           'renderVersion': local_worker.RENDER_VERSION})
        with patch.object(local_worker, 'render_verified', side_effect=local_worker.ChildStillRunning('stuck')):
            self.assertTrue(local_worker.run_one(self.jobs, artifact_dir=self.artifacts))
        with self.jobs.connect() as db:
            execution = db.execute('SELECT stopped_at FROM job_executions WHERE job_id=?', (job,)).fetchone()
        self.assertIsNone(execution['stopped_at'])
        self.revisions.begin_deletion(self.project['id'])
        self.assertFalse(self.cleanup())
        self.assertIsNotNone(self.jobs.get(job))

    def test_worker_entrypoint_processes_pending_project_jobs(self):
        identity = bind(components(projects=self.revisions.database, jobs=self.jobs.database, artifacts=self.artifacts))
        job, output = self.completed(self.project['id'])
        self.revisions.begin_deletion(self.project['id'])
        result = subprocess.run([sys.executable, str(ROOT / 'workers/media/local_worker.py'),
                                 str(self.jobs.database), '--projects', str(self.revisions.database),
                                 '--artifacts', str(self.artifacts)], cwd=ROOT, capture_output=True, text=True, timeout=15,
                                env={**os.environ, 'CUTFLOW_INSTANCE_ID': identity, 'CUTFLOW_RECOVERY_ID': ''})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(self.jobs.get(job))
        self.assertFalse(output.exists())
        self.assertTrue(self.revisions.project_deleting(self.project['id']))


class ProjectScrubTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.artifacts = self.root / 'artifacts'
        self.artifacts.mkdir()
        self.jobs = LocalJobs(self.root / 'jobs.sqlite')
        self.revisions = LocalRevisions(self.root / 'projects.sqlite')
        self.uploads = LocalUploads(self.root / 'uploads')
        identity = bind(components(self.revisions.database, self.jobs.database, self.uploads.root, self.artifacts))
        env = patch.dict(os.environ, {'CUTFLOW_INSTANCE_ID': identity, 'CUTFLOW_RECOVERY_ID': ''})
        env.start()
        self.addCleanup(env.stop)
        data = b'private original video'
        self.digest = hashlib.sha256(data).hexdigest()
        self.upload = self.uploads.create(len(data), self.digest, request_key='upload-key')
        self.uploads.append(self.upload, 0, data)
        self.source = self.uploads.finish(self.upload)
        self.sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '私密原话'}]
        self.first = self.revisions.create(self.sentences, [], 45000, '', request_key='project-key', upload_id=self.upload)
        self.second = self.revisions.create(self.sentences, [], 45000, '', upload_id=self.upload)

    def pending(self, project_id):
        return next(row for row in self.revisions.pending_deletions() if row['id'] == project_id)

    def scrub(self, project):
        return scrub_pending_project(self.revisions, self.jobs, self.uploads, project, self.artifacts)

    def test_worker_preflight_rejects_missing_and_wrong_stores_without_cleaning(self):
        self.revisions.begin_deletion(self.first['id'])
        self.revisions.begin_deletion(self.second['id'])
        bad_db = self.root / 'wrong.sqlite'
        with closing(sqlite3.connect(bad_db)) as db:
            db.execute('CREATE TABLE unrelated (id INTEGER)')
            db.commit()
        missing_jobs = self.root / 'missing-jobs.sqlite'
        missing_uploads = self.root / 'missing-uploads'
        missing_artifacts = self.root / 'missing-artifacts'
        cases = [
            (missing_jobs, self.revisions.database, self.artifacts, self.uploads.root),
            (bad_db, self.revisions.database, self.artifacts, self.uploads.root),
            (self.jobs.database, bad_db, self.artifacts, self.uploads.root),
            (self.jobs.database, self.revisions.database, missing_artifacts, self.uploads.root),
            (self.jobs.database, self.revisions.database, self.artifacts, missing_uploads),
        ]
        for jobs_db, projects_db, artifacts, uploads in cases:
            with self.subTest(jobs=jobs_db, projects=projects_db, artifacts=artifacts, uploads=uploads):
                result = subprocess.run([sys.executable, str(ROOT / 'workers/media/local_worker.py'), str(jobs_db),
                    '--projects', str(projects_db), '--artifacts', str(artifacts), '--uploads', str(uploads)],
                    cwd=ROOT, capture_output=True, timeout=20)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(self.revisions.project_needs_scrub(self.first['id']))
                self.assertTrue(self.revisions.project_needs_scrub(self.second['id']))
                self.assertTrue(self.source.exists())
        self.assertFalse(missing_jobs.exists())
        self.assertFalse(missing_uploads.exists())
        self.assertFalse(missing_artifacts.exists())
        recovered = subprocess.run([sys.executable, str(ROOT / 'workers/media/local_worker.py'), str(self.jobs.database),
            '--projects', str(self.revisions.database), '--artifacts', str(self.artifacts),
            '--uploads', str(self.uploads.root)], cwd=ROOT, capture_output=True, timeout=20)
        self.assertEqual(recovered.returncode, 0, recovered.stderr.decode(errors='replace'))
        self.assertFalse(self.revisions.project_needs_scrub(self.first['id']))
        self.assertFalse(self.revisions.project_needs_scrub(self.second['id']))
        self.assertFalse(self.source.exists())

    def test_observation_records_configuration_and_recovers_after_restart(self):
        self.revisions.begin_deletion(self.first['id'])
        local_worker.cleanup_once(self.uploads, self.jobs, None, self.revisions)
        receipt = self.revisions.deletion_receipts()['deletions'][0]
        self.assertEqual(receipt['lastAttempt']['reason'], 'CONFIGURATION_REQUIRED')
        self.assertIsInstance(receipt['lastAttempt']['observedAt'], int)
        restarted = LocalRevisions(self.revisions.database)
        self.assertEqual(restarted.deletion_receipts()['deletions'][0]['lastAttempt'], receipt['lastAttempt'])
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, restarted)
        receipt = restarted.deletion_receipts()['deletions'][0]
        self.assertEqual(receipt['state'], 'RESIDUAL_REVIEW')
        self.assertNotIn('lastAttempt', receipt)
        self.assertFalse(restarted.record_cleanup_observation(self.first['id'], 'CLEANUP_ERROR'))
        self.assertTrue(self.source.exists())  # The other active project still owns the shared source.
        with self.assertRaises(ValueError):
            restarted.record_cleanup_observation(self.second['id'], 'raw private details')

    def test_missing_artifact_directory_observed_then_retries(self):
        self.revisions.begin_deletion(self.first['id'])
        missing = self.root / 'missing'
        local_worker.cleanup_once(self.uploads, self.jobs, missing, self.revisions)
        self.assertEqual(self.revisions.deletion_receipts()['deletions'][0]['lastAttempt']['reason'],
                         'ARTIFACT_DIRECTORY_UNAVAILABLE')
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        self.assertEqual(self.revisions.deletion_receipts()['deletions'][0]['state'], 'RESIDUAL_REVIEW')

    def test_missing_upload_configuration_is_reported_and_recovers(self):
        self.revisions.begin_deletion(self.first['id'])
        local_worker.cleanup_once(None, self.jobs, self.artifacts, self.revisions)
        self.assertEqual(self.revisions.deletion_receipts()['deletions'][0]['lastAttempt']['reason'], 'CONFIGURATION_REQUIRED')
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        self.assertEqual(self.revisions.deletion_receipts()['deletions'][0]['state'], 'RESIDUAL_REVIEW')

    def test_remaining_artifact_is_observed_and_removed_on_retry(self):
        self.revisions.begin_deletion(self.first['id'])
        job = self.jobs.create('preview', {'projectId': self.first['id']})
        path = self.artifacts / f'{job}-{"a" * 32}.mp4'
        path.write_bytes(b'private artifact')
        with patch.object(local_worker, 'cleanup_artifacts'), patch('project_cleanup.cleanup_artifacts'):
            local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        self.assertEqual(self.revisions.deletion_receipts()['deletions'][0]['lastAttempt']['reason'], 'ARTIFACTS_REMAIN')
        self.assertTrue(path.exists())
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        self.assertFalse(path.exists())
        self.assertEqual(self.revisions.deletion_receipts()['deletions'][0]['state'], 'RESIDUAL_REVIEW')

    def test_diagnostics_table_missing_does_not_break_receipts_or_cleanup(self):
        self.revisions.begin_deletion(self.first['id'])
        with self.revisions.connect() as db:
            db.execute('DROP TABLE project_cleanup_observations')
        self.assertEqual(self.revisions.deletion_receipts()['deletions'][0]['state'], 'CLEANING')
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        self.assertEqual(self.revisions.deletion_receipts()['deletions'][0]['state'], 'RESIDUAL_REVIEW')

    def test_observation_write_failure_does_not_block_other_project(self):
        self.revisions.begin_deletion(self.first['id'])
        self.revisions.begin_deletion(self.second['id'])
        def cleanup(revisions, jobs, uploads, project, artifact_dir, observation):
            if project['id'] == self.first['id']:
                observation.append('CLEANUP_ERROR')
                return False
            return scrub_pending_project(revisions, jobs, uploads, project, artifact_dir, observation)
        with patch.object(local_worker, 'scrub_pending_project', side_effect=cleanup), \
             patch.object(self.revisions, 'record_cleanup_observation', side_effect=sqlite3.OperationalError('injected')):
            local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        self.assertTrue(self.revisions.project_needs_scrub(self.first['id']))
        self.assertFalse(self.revisions.project_needs_scrub(self.second['id']))

    def test_cleanup_exception_is_sanitized_and_retried(self):
        self.revisions.begin_deletion(self.first['id'])
        with patch.object(local_worker, 'scrub_pending_project', side_effect=OSError('private path or content')):
            local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        receipt = self.revisions.deletion_receipts()['deletions'][0]
        self.assertEqual(receipt['lastAttempt']['reason'], 'CLEANUP_ERROR')
        self.assertNotIn('private path or content', str(receipt))
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        self.assertEqual(self.revisions.deletion_receipts()['deletions'][0]['state'], 'RESIDUAL_REVIEW')

    def test_cross_account_upload_mismatch_blocks_before_touching_foreign_data(self):
        data = b'other account private video'
        owner_a, owner_b = 'a' * 32, 'b' * 32
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=owner_b)
        self.uploads.append(upload, 0, data, owner_id=owner_b)
        source = self.uploads.finish(upload, owner_id=owner_b)
        # Deliberately bypass the API's ownership check to model corrupt or legacy metadata.
        project = self.revisions.create(self.sentences, [], 45000, '', upload_id=upload, owner_id=owner_a)
        job = self.jobs.create('analyze', {'uploadId': upload}, owner_id=owner_b)
        self.assertFalse(self.uploads.erase_retired(upload, expected_owner=owner_a))
        self.assertTrue(self.revisions.begin_deletion(project['id'], owner_id=owner_a))
        self.assertFalse(self.scrub(self.pending(project['id'])))
        self.assertTrue(source.is_file())
        self.assertEqual(self.jobs.get(job, owner_b)['state'], 'QUEUED')
        self.assertTrue(self.revisions.project_needs_scrub(project['id']))
        with self.revisions.connect() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM project_cleanup_associations WHERE project_id=?', (project['id'],)).fetchone())
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        receipt = self.revisions.deletion_receipts(owner_id=owner_a)['deletions'][0]
        self.assertEqual(receipt['lastAttempt']['reason'], 'CONSISTENCY_REVIEW')
        self.assertNotIn(upload, str(receipt))
        self.assertEqual(self.revisions.deletion_receipts(owner_id=owner_b)['deletions'], [])

    def test_foreign_analysis_job_blocks_cleanup_before_cancellation(self):
        data = b'owned source'
        owner_a, owner_b = 'a' * 32, 'b' * 32
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=owner_a)
        self.uploads.append(upload, 0, data, owner_id=owner_a)
        source = self.uploads.finish(upload, owner_id=owner_a)
        project = self.revisions.create(self.sentences, [], 45000, '', upload_id=upload, owner_id=owner_a)
        job = self.jobs.create('analyze', {'uploadId': upload}, owner_id=owner_b)
        self.assertTrue(self.revisions.begin_deletion(project['id'], owner_id=owner_a))
        with self.assertRaisesRegex(ValueError, 'Ambiguous upload job'):
            self.scrub(self.pending(project['id']))
        self.assertTrue(source.is_file())
        self.assertEqual(self.jobs.get(job, owner_b)['state'], 'QUEUED')
        self.assertTrue(self.revisions.project_needs_scrub(project['id']))

    def test_blocker_diagnostics_distinguish_project_and_retired_upload(self):
        project_job = self.jobs.create('preview', {'projectId': self.first['id']})
        project_attempt = self.jobs.claim(kind='preview')
        analysis_job = self.jobs.create('analyze', {'uploadId': self.upload})
        analysis_attempt = self.jobs.claim(kind='analyze')
        self.assertEqual(project_attempt['id'], project_job)
        self.assertEqual(analysis_attempt['id'], analysis_job)
        self.assertTrue(self.jobs.has_unconfirmed_cleanup_execution(self.first['id']))
        self.assertFalse(self.jobs.has_unconfirmed_cleanup_execution(self.second['id']))
        self.assertTrue(self.jobs.has_unconfirmed_cleanup_execution(self.second['id'], self.upload))
        self.jobs.acknowledge_stopped(project_job, project_attempt['token'])
        self.assertFalse(self.jobs.has_unconfirmed_cleanup_execution(self.first['id']))
        self.assertTrue(self.jobs.has_unconfirmed_cleanup_execution(self.first['id'], self.upload))
        self.jobs.acknowledge_stopped(analysis_job, analysis_attempt['token'])
        self.assertFalse(self.jobs.has_unconfirmed_cleanup_execution(self.first['id'], self.upload))

    def test_shared_upload_retained_then_last_reference_waits_for_analysis(self):
        self.revisions.save(self.first['id'], self.first['intentId'], 0, 's1', 's1', [], 'contain')
        completed = self.jobs.create('analyze', {'uploadId': self.upload, 'topic': '私密主题'}, request_key='analysis')
        claim = self.jobs.claim(kind='analyze')
        self.assertTrue(self.jobs.finish(completed, claim['token'], {'transcript': {'text': '私密原话'}}))
        self.jobs.acknowledge_stopped(completed, claim['token'])
        self.revisions.begin_deletion(self.first['id'])
        first_pending = self.pending(self.first['id'])
        self.assertTrue(self.scrub(first_pending))
        self.assertTrue(self.source.exists())
        self.assertIsNotNone(self.jobs.get(completed))
        self.assertIsNotNone(self.revisions.get_project(self.second['id']))
        with self.assertRaisesRegex(ValueError, 'IDEMPOTENCY_EXPIRED'):
            self.revisions.create(self.sentences, [], 45000, '', request_key='project-key', upload_id=self.upload)
        with self.revisions.connect() as db:
            first_row = db.execute('SELECT * FROM projects WHERE id=?', (self.first['id'],)).fetchone()
            self.assertEqual((first_row['transcript'], first_row['cues'], first_row['upload_id']), ('[]', '[]', None))
            self.assertEqual(first_row['lifecycle_state'], 'DELETING')
            self.assertIsNotNone(first_row['scrubbed_at'])
            self.assertEqual(db.execute('SELECT count(*) FROM revisions WHERE project_id=?', (self.first['id'],)).fetchone()[0], 0)
        running = self.jobs.create('analyze', {'uploadId': self.upload, 'topic': '另一个主题'})
        active = self.jobs.claim(kind='analyze')
        self.assertEqual(active['id'], running)
        scratch = self.artifacts / f".cf-a-{running}-{active['token']}-abcdefgh"
        scratch.mkdir()
        (scratch / 'speech.wav').write_bytes(b'partial audio')
        self.revisions.begin_deletion(self.second['id'])
        second_pending = self.pending(self.second['id'])
        self.assertFalse(self.scrub(second_pending))
        self.assertEqual(self.jobs.get(running)['state'], 'CANCELLED')
        self.assertTrue(self.source.exists())
        self.assertTrue(scratch.exists())
        self.jobs.acknowledge_stopped(running, active['token'])
        self.assertTrue(self.scrub(second_pending))
        self.assertFalse(self.source.exists())
        self.assertFalse(scratch.exists())
        self.assertIsNone(self.jobs.get(running))
        self.assertIsNone(self.jobs.get(completed))
        self.assertEqual(self.revisions.retired_upload_status(self.upload), 'CLEANED')
        with self.assertRaisesRegex(UploadError, 'UPLOAD_CLOSED'):
            self.uploads.create(len(b'private original video'), self.digest, request_key='upload-key')
        self.assertTrue(self.revisions.project_deleting(self.second['id']))
        self.assertTrue(self.scrub(second_pending))

    def test_failed_upload_removal_retries_without_scrubbing_project(self):
        self.revisions.begin_deletion(self.first['id'])
        self.revisions.begin_deletion(self.second['id'])
        pending = self.pending(self.second['id'])
        with patch.object(self.uploads, 'erase_retired', side_effect=PermissionError('locked')):
            with self.assertRaises(PermissionError):
                self.scrub(pending)
        self.assertTrue(self.source.exists())
        self.assertTrue(self.revisions.project_needs_scrub(self.second['id']))
        self.assertEqual(self.revisions.retired_upload_status(self.upload), 'PENDING')
        self.assertTrue(self.scrub(pending))
        self.assertFalse(self.source.exists())
        self.assertFalse(self.revisions.project_needs_scrub(self.second['id']))

    def test_interrupted_upload_removal_can_resume(self):
        self.revisions.begin_deletion(self.first['id'])
        self.revisions.begin_deletion(self.second['id'])
        pending = self.pending(self.second['id'])
        self.source.unlink()
        self.assertTrue(self.scrub(pending))
        self.assertEqual(self.revisions.retired_upload_status(self.upload), 'CLEANED')
        with self.uploads.connect() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM uploads WHERE id=?', (self.upload,)).fetchone())

    def _assert_recovery_after_process_exit(self, point):
        job = self.jobs.create('analyze', {'uploadId': self.upload, 'topic': '私密主题'})
        attempt = self.jobs.claim(kind='analyze')
        self.assertTrue(self.jobs.finish(job, attempt['token'], {'transcript': {'text': '私密原话'}}))
        self.assertTrue(self.jobs.acknowledge_stopped(job, attempt['token']))
        self.assertTrue(self.revisions.begin_deletion(self.first['id']))
        self.assertTrue(self.revisions.begin_deletion(self.second['id']))
        code = """import os, sys
from pathlib import Path
from apps.api.local_jobs import LocalJobs
from apps.api.local_revisions import LocalRevisions
from apps.api.local_uploads import LocalUploads
from workers.media.project_cleanup import cleanup_retired_upload
root, upload_id, point = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
revisions = LocalRevisions(root / 'projects.sqlite')
jobs = LocalJobs(root / 'jobs.sqlite')
uploads = LocalUploads(root / 'uploads')
if point == 'after_jobs':
    uploads.erase_retired = lambda *args, **kwargs: os._exit(73)
elif point == 'after_unlink':
    target = uploads._path(upload_id)
    path_type = type(target)
    original = path_type.unlink
    def interrupted(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if path == target:
            os._exit(73)
        return result
    path_type.unlink = interrupted
elif point == 'after_upload_commit':
    revisions.mark_retired_upload_cleaned = lambda *args: os._exit(73)
cleanup_retired_upload(revisions, jobs, uploads, upload_id, root / 'artifacts')
raise SystemExit(1)
"""
        crashed = subprocess.run([sys.executable, '-c', code, str(self.root), self.upload, point],
                                 cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(crashed.returncode, 73, crashed.stderr)
        self.assertEqual(self.revisions.retired_upload_status(self.upload), 'PENDING')
        self.assertIsNone(self.jobs.get(job))
        self.assertEqual(self.source.exists(), point == 'after_jobs')
        self.assertIsNone(self.revisions.get_project(self.first['id']))
        with self.uploads.connect() as db:
            present = db.execute('SELECT 1 FROM uploads WHERE id=?', (self.upload,)).fetchone() is not None
        self.assertEqual(present, point != 'after_upload_commit')
        result = subprocess.run([sys.executable, str(ROOT / 'workers/media/local_worker.py'),
                                 str(self.jobs.database), '--projects', str(self.revisions.database),
                                 '--artifacts', str(self.artifacts), '--uploads', str(self.uploads.root)],
                                cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.revisions.retired_upload_status(self.upload), 'CLEANED')
        self.assertFalse(self.source.exists())
        self.assertEqual(self.revisions.pending_deletions(), [])
        with self.assertRaisesRegex(UploadError, 'UPLOAD_CLOSED'):
            self.uploads.create(len(b'private original video'), self.digest, request_key='upload-key')
        receipts = self.revisions.deletion_receipts()['deletions']
        self.assertTrue(all(item['state'] == 'RESIDUAL_REVIEW' for item in receipts))

    def test_process_exit_after_job_cleanup_can_resume(self):
        self._assert_recovery_after_process_exit('after_jobs')

    def test_process_exit_after_file_removal_before_commit_can_resume(self):
        self._assert_recovery_after_process_exit('after_unlink')

    def test_process_exit_after_upload_commit_can_resume(self):
        self._assert_recovery_after_process_exit('after_upload_commit')

    def test_worker_entrypoint_scrubs_both_projects_and_retired_upload(self):
        self.revisions.begin_deletion(self.first['id'])
        self.revisions.begin_deletion(self.second['id'])
        result = subprocess.run([sys.executable, str(ROOT / 'workers/media/local_worker.py'),
                                 str(self.jobs.database), '--projects', str(self.revisions.database),
                                 '--artifacts', str(self.artifacts), '--uploads', str(self.uploads.root)],
                                cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.source.exists())
        self.assertEqual(self.revisions.pending_deletions(), [])
        self.assertTrue(self.revisions.project_deleting(self.first['id']))
        self.assertTrue(self.revisions.project_deleting(self.second['id']))

    def test_shared_upload_restart_keeps_reference_guard(self):
        self.assertTrue(self.revisions.begin_deletion(self.first['id']))
        reopened = LocalRevisions(self.revisions.database)
        third = reopened.create(self.sentences, [], 45000, '', upload_id=self.upload)
        self.assertIsNotNone(third)
        self.assertTrue(reopened.begin_deletion(self.second['id']))
        self.assertFalse(reopened.upload_retiring(self.upload))
        self.assertIsNone(reopened.retired_upload_status(self.upload))
        self.assertTrue(reopened.begin_deletion(third['id']))
        restarted = LocalRevisions(self.revisions.database)
        self.assertTrue(restarted.upload_retiring(self.upload))
        self.assertEqual(restarted.retired_upload_status(self.upload), 'PENDING')
        with self.assertRaisesRegex(ValueError, 'UPLOAD_UNAVAILABLE'):
            restarted.create(self.sentences, [], 45000, '', upload_id=self.upload)
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, restarted)
        self.assertFalse(self.source.exists())
        self.assertEqual(restarted.retired_upload_status(self.upload), 'CLEANED')

    def test_request_key_tombstones_expire_after_retention(self):
        self.assertTrue(self.revisions.begin_deletion(self.first['id']))
        self.assertTrue(self.revisions.begin_deletion(self.second['id']))
        for project in self.revisions.pending_deletions():
            if self.revisions.project_needs_scrub(project['id']):
                self.assertTrue(self.scrub(project))
        self.assertEqual(self.revisions.pending_deletions(), [])
        with self.revisions.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM deleted_project_request_keys').fetchone()[0], 1)
        with self.uploads.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM retired_upload_request_keys').fetchone()[0], 1)
        with self.revisions.connect() as db:
            db.execute('UPDATE deleted_project_request_keys SET deleted_at=unixepoch()-?', (PROJECT_KEY_RETENTION + 1,))
        with self.uploads.connect() as db:
            db.execute('UPDATE retired_upload_request_keys SET retired_at=unixepoch()-?', (UPLOAD_KEY_RETENTION + 1,))
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        with self.revisions.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM deleted_project_request_keys').fetchone()[0], 0)
        with self.uploads.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM retired_upload_request_keys').fetchone()[0], 0)
        replacement = self.revisions.create(self.sentences, [], 45000, '', request_key='project-key')
        self.assertNotEqual(replacement['id'], self.first['id'])
        self.assertIsNotNone(self.uploads.create(len(b'private original video'), self.digest, request_key='upload-key'))
        with self.assertRaises(ValueError):
            self.revisions.prune_deleted_request_keys(0)
        with self.assertRaises(ValueError):
            self.uploads.prune_retired_request_keys(0)

    def test_retired_upload_refuses_symlink_like_path(self):
        path_type = type(self.source)
        original = path_type.is_symlink
        def link(path):
            return True if path.resolve() == self.source.resolve() else original(path)
        with patch.object(path_type, 'is_symlink', link):
            self.assertFalse(self.uploads.erase_retired(self.upload))
        self.assertTrue(self.source.exists())

    def test_pending_pagination_does_not_skip_after_successful_scrubs(self):
        pending = [{'id': f'{index:03}', 'uploadId': None} for index in range(151)]
        seen = []
        revisions = SimpleNamespace(
            expire_due=lambda: 0,
            pending_deletions_batch=lambda limit, after_id: [item for item in pending if item['id'] > after_id][:limit])
        uploads = SimpleNamespace(cleanup_expired=lambda: 0)
        def scrub(_revisions, _jobs, _uploads, project, _artifacts, _observation):
            seen.append(project['id'])
            if int(project['id']) % 2 == 0:
                pending.remove(project)
        with patch.object(local_worker, 'cleanup_artifacts'), patch.object(local_worker, 'scrub_pending_project', side_effect=scrub):
            local_worker.cleanup_once(uploads, self.jobs, self.artifacts, revisions)
        self.assertEqual(len(seen), 151)
        self.assertEqual(len(set(seen)), 151)

    def test_scan_does_not_skip_when_another_worker_removes_earlier_rows(self):
        pending = [{'id': f'{index:03}', 'uploadId': None} for index in range(151)]
        seen, calls = [], []
        def scan(limit, after_id):
            calls.append(after_id)
            if after_id:
                pending[:] = [item for item in pending if int(item['id']) >= 50]
            return [item for item in pending if item['id'] > after_id][:limit]
        revisions = SimpleNamespace(expire_due=lambda: 0, pending_deletions_batch=scan)
        uploads = SimpleNamespace(cleanup_expired=lambda: 0)
        def scrub(_revisions, _jobs, _uploads, project, _artifacts, _observation):
            seen.append(project['id'])
        with patch.object(local_worker, 'cleanup_artifacts'), patch.object(local_worker, 'scrub_pending_project', side_effect=scrub):
            local_worker.cleanup_once(uploads, self.jobs, self.artifacts, revisions)
        self.assertEqual(seen, [f'{index:03}' for index in range(151)])
        self.assertEqual(calls, ['', '099'])

    def test_database_cursor_survives_other_cleaner_removing_earlier_rows(self):
        projects = [self.revisions.create(self.sentences, [], 45000, '') for _ in range(5)]
        for project in projects:
            self.assertTrue(self.revisions.begin_deletion(project['id']))
        first_page = self.revisions.pending_deletions_batch(limit=2)
        self.assertEqual(len(first_page), 2)
        cursor = first_page[-1]['id']
        with self.revisions.connect() as db:
            db.execute('UPDATE projects SET scrubbed_at=unixepoch() WHERE id=?', (first_page[0]['id'],))
        rest = self.revisions.pending_deletions_batch(after_id=cursor, limit=10)
        self.assertEqual({p['id'] for p in first_page + rest}, {p['id'] for p in projects})
        self.assertEqual(len(rest), 3)
        self.assertEqual(self.revisions.pending_deletions_batch(after_id=rest[-1]['id']), [])
        with self.assertRaises(ValueError):
            self.revisions.pending_deletions_batch(after_id='x' * 129)

    def test_worker_expires_project_without_api_and_preserves_shared_source(self):
        with self.revisions.connect() as db:
            db.execute('UPDATE projects SET expires_at=unixepoch()-1 WHERE id=?', (self.first['id'],))
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        self.assertTrue(self.revisions.project_deleting(self.first['id']))
        self.assertFalse(self.revisions.project_needs_scrub(self.first['id']))
        self.assertTrue(self.revisions.project_active(self.second['id']))
        self.assertTrue(self.source.exists())
