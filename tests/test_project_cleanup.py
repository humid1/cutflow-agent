import sys
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/api'))
sys.path.insert(0, str(ROOT / 'workers/media'))
from local_jobs import LocalJobs
from local_revisions import LocalRevisions
from project_cleanup import cleanup_project_jobs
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
