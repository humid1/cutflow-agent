import sys
import hashlib
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/api'))
sys.path.insert(0, str(ROOT / 'workers/media'))
from local_jobs import LocalJobs
from local_revisions import LocalRevisions
from local_uploads import LocalUploads, UploadError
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
        self.assertTrue(self.cleanup())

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

    def test_running_worker_acknowledges_stop_before_cleanup(self):
        job = self.jobs.create('preview', {'projectId': self.project['id'], 'source': 'input',
                                           'document': {}, 'revision': 1})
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

    def test_failed_child_termination_does_not_acknowledge_execution(self):
        job = self.jobs.create('preview', {'projectId': self.project['id'], 'source': 'input',
                                           'document': {}, 'revision': 1})
        with patch.object(local_worker, 'render_verified', side_effect=local_worker.ChildStillRunning('stuck')):
            self.assertTrue(local_worker.run_one(self.jobs, artifact_dir=self.artifacts))
        with self.jobs.connect() as db:
            execution = db.execute('SELECT stopped_at FROM job_executions WHERE job_id=?', (job,)).fetchone()
        self.assertIsNone(execution['stopped_at'])
        self.revisions.begin_deletion(self.project['id'])
        self.assertFalse(self.cleanup())
        self.assertIsNotNone(self.jobs.get(job))

    def test_worker_entrypoint_processes_pending_project_jobs(self):
        job, output = self.completed(self.project['id'])
        self.revisions.begin_deletion(self.project['id'])
        result = subprocess.run([sys.executable, str(ROOT / 'workers/media/local_worker.py'),
                                 str(self.jobs.database), '--projects', str(self.revisions.database),
                                 '--artifacts', str(self.artifacts)], cwd=ROOT, capture_output=True, text=True, timeout=15)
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

    def test_retired_upload_refuses_symlink_like_path(self):
        path_type = type(self.source)
        original = path_type.is_symlink
        def link(path):
            return True if path.resolve() == self.source.resolve() else original(path)
        with patch.object(path_type, 'is_symlink', link):
            self.assertFalse(self.uploads.erase_retired(self.upload))
        self.assertTrue(self.source.exists())

    def test_pending_pagination_does_not_skip_after_successful_scrubs(self):
        pending = [{'id': str(index), 'uploadId': None} for index in range(151)]
        seen = []
        revisions = SimpleNamespace(
            expire_due=lambda: 0,
            pending_deletions=lambda limit, offset: pending[offset:offset + limit],
            project_needs_scrub=lambda project_id: any(item['id'] == project_id for item in pending))
        uploads = SimpleNamespace(cleanup_expired=lambda: 0)
        def scrub(_revisions, _jobs, _uploads, project, _artifacts):
            seen.append(project['id'])
            if int(project['id']) % 2 == 0:
                pending.remove(project)
        with patch.object(local_worker, 'cleanup_artifacts'), patch.object(local_worker, 'scrub_pending_project', side_effect=scrub):
            local_worker.cleanup_once(uploads, self.jobs, self.artifacts, revisions)
        self.assertEqual(len(seen), 151)
        self.assertEqual(len(set(seen)), 151)

    def test_worker_expires_project_without_api_and_preserves_shared_source(self):
        with self.revisions.connect() as db:
            db.execute('UPDATE projects SET expires_at=unixepoch()-1 WHERE id=?', (self.first['id'],))
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        self.assertTrue(self.revisions.project_deleting(self.first['id']))
        self.assertFalse(self.revisions.project_needs_scrub(self.first['id']))
        self.assertTrue(self.revisions.project_active(self.second['id']))
        self.assertTrue(self.source.exists())
