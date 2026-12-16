import sys
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'workers/media'))
sys.path.insert(0, str(ROOT / 'apps/api'))
from artifact_cleanup import cleanup_artifacts
from local_jobs import LocalJobs


class ArtifactCleanupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.artifacts = self.root / 'artifacts'
        self.artifacts.mkdir()
        self.jobs = LocalJobs(self.root / 'jobs.sqlite')

    def attempt(self, kind='preview'):
        job_id = self.jobs.create(kind, {})
        return job_id, self.jobs.claim(kind=kind)['token']

    def files(self, job_id, token):
        output = self.artifacts / f'{job_id}-{token}.mp4'
        output.write_bytes(b'video')
        temp = self.artifacts / f'.cutflow-render-{job_id}-{token}-abcdefgh'
        temp.mkdir()
        (temp / 'candidate.mp4').write_bytes(b'partial')
        return output, temp

    def test_active_and_published_protected_cancelled_and_expired_removed(self):
        active, active_token = self.attempt()
        active_files = self.files(active, active_token)
        published, published_token = self.attempt('export')
        published_files = self.files(published, published_token)
        self.assertTrue(self.jobs.finish(published, published_token, {'artifact': published_files[0].name}))
        cancelled, cancelled_token = self.attempt()
        cancelled_files = self.files(cancelled, cancelled_token)
        self.assertTrue(self.jobs.cancel(cancelled))
        expired, expired_token = self.attempt()
        expired_files = self.files(expired, expired_token)
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET lease_until=unixepoch()-1 WHERE id=?', (expired,))
        self.assertEqual(cleanup_artifacts(self.jobs, self.artifacts), 5)
        self.assertTrue(all(path.exists() for path in active_files))
        self.assertTrue(published_files[0].exists())
        self.assertFalse(published_files[1].exists())
        self.assertTrue(all(not path.exists() for path in cancelled_files + expired_files))
        self.assertEqual(cleanup_artifacts(self.jobs, self.artifacts), 0)

    def test_old_attempt_removed_while_retry_is_protected(self):
        job, old = self.attempt()
        old_files = self.files(job, old)
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET lease_until=unixepoch()-1 WHERE id=?', (job,))
        self.jobs.reap()
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET available_at=0 WHERE id=?', (job,))
        new = self.jobs.claim(kind='preview')['token']
        new_files = self.files(job, new)
        self.assertEqual(cleanup_artifacts(self.jobs, self.artifacts), 2)
        self.assertTrue(all(not path.exists() for path in old_files))
        self.assertTrue(all(path.exists() for path in new_files))

    def test_unknown_ambiguous_and_malformed_are_preserved(self):
        job, token = self.attempt()
        output, temp = self.files(job, token)
        self.jobs.cancel(job)
        (temp / 'unexpected').write_text('keep')
        unknown = self.artifacts / f'{"a" * 32}-{"b" * 32}.mp4'
        unknown.write_text('keep')
        legacy = self.artifacts / '.cutflow-render-abcdefgh'
        legacy.mkdir()
        cleanup_artifacts(self.jobs, self.artifacts)
        self.assertFalse(output.exists())
        self.assertTrue((temp / 'candidate.mp4').exists())
        self.assertTrue(unknown.exists())
        self.assertTrue(legacy.exists())
        job2, token2 = self.attempt('export')
        out2, temp2 = self.files(job2, token2)
        self.jobs.finish(job2, token2, {})
        cleanup_artifacts(self.jobs, self.artifacts)
        self.assertTrue(out2.exists())
        self.assertTrue(temp2.exists())
        with self.jobs.connect() as db:
            db.execute("UPDATE jobs SET result='not json' WHERE id=?", (job2,))
        cleanup_artifacts(self.jobs, self.artifacts)
        self.assertTrue(out2.exists())
        self.assertTrue(temp2.exists())

    def test_failed_unlink_retried(self):
        job, token = self.attempt()
        output, temp = self.files(job, token)
        self.jobs.cancel(job)
        original = Path.unlink
        def fail_output(path, *args, **kwargs):
            if path.resolve() == output.resolve():
                raise PermissionError('busy')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'unlink', fail_output), self.assertLogs(level='WARNING'):
            cleanup_artifacts(self.jobs, self.artifacts)
        self.assertTrue(output.exists())
        self.assertFalse(temp.exists())
        self.assertEqual(cleanup_artifacts(self.jobs, self.artifacts), 1)
        self.assertFalse(output.exists())

    def analysis_files(self, job_id, token):
        temp = self.artifacts / f'.cf-a-{job_id}-{token}-abcdefgh'
        temp.mkdir()
        (temp / 'speech.wav').write_bytes(b'audio')
        (temp / 'transcript.json').write_text('{}')
        return temp

    def test_analysis_directories_respect_leases_and_remove_abandoned_work(self):
        active, active_token = self.attempt('analyze')
        active_temp = self.analysis_files(active, active_token)
        cancelled, cancelled_token = self.attempt('analyze')
        cancelled_temp = self.analysis_files(cancelled, cancelled_token)
        self.jobs.cancel(cancelled)
        finished, finished_token = self.attempt('analyze')
        finished_temp = self.analysis_files(finished, finished_token)
        self.assertTrue(self.jobs.finish(finished, finished_token, {'transcript': {}}))
        expired, expired_token = self.attempt('analyze')
        expired_temp = self.analysis_files(expired, expired_token)
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET lease_until=unixepoch()-1 WHERE id=?', (expired,))
        self.assertEqual(cleanup_artifacts(self.jobs, self.artifacts), 3)
        self.assertTrue((active_temp / 'speech.wav').exists())
        self.assertTrue(all(not path.exists() for path in (cancelled_temp, finished_temp, expired_temp)))

    def test_analysis_unknown_content_and_unknown_job_are_left_intact(self):
        job, token = self.attempt('analyze')
        temp = self.analysis_files(job, token)
        self.jobs.cancel(job)
        unexpected = temp / 'unexpected'
        unexpected.write_text('keep')
        unknown = self.analysis_files('a' * 32, 'b' * 32)
        self.assertEqual(cleanup_artifacts(self.jobs, self.artifacts), 0)
        self.assertTrue(unexpected.exists())
        self.assertTrue((temp / 'speech.wav').exists())
        self.assertTrue(unknown.exists())

    def test_render_subtitle_file_is_removed_with_stale_attempt(self):
        job, token = self.attempt()
        output, temp = self.files(job, token)
        (temp / 'captions.ass').write_text('private captions')
        self.jobs.cancel(job)
        self.assertEqual(cleanup_artifacts(self.jobs, self.artifacts), 2)
        self.assertFalse(output.exists())
        self.assertFalse(temp.exists())

    def test_killed_analysis_process_leaves_recoverable_attempt_directory(self):
        job, token = self.attempt('analyze')
        marker = self.root / 'ready'
        script = '''
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import analyze
analyze.probe = lambda source: {'durationMs': 60000}
def extract(source, output):
    output.write_bytes(b'private audio')
    Path(sys.argv[3]).touch()
    time.sleep(30)
analyze.extract_audio = extract
analyze.analyze(Path('source'), Path('model'), 'topic', work_root=Path(sys.argv[2]), attempt_id=sys.argv[4])
'''
        process = subprocess.Popen([sys.executable, '-c', script, str(ROOT / 'workers/media'),
                                    str(self.artifacts), str(marker), f'{job}-{token}'],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline and process.poll() is None:
                time.sleep(0.01)
            self.assertTrue(marker.exists())
            leftovers = list(self.artifacts.glob('.cf-a-*'))
            self.assertEqual(len(leftovers), 1)
            self.assertTrue((leftovers[0] / 'speech.wav').exists())
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
        self.assertEqual(cleanup_artifacts(self.jobs, self.artifacts), 0)
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET lease_until=unixepoch()-1 WHERE id=?', (job,))
        self.assertEqual(cleanup_artifacts(self.jobs, self.artifacts), 1)
        self.assertFalse(leftovers[0].exists())
