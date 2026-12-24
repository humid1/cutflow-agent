import importlib.util
import hashlib
import tempfile
import subprocess
import sqlite3
import threading
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'workers/media'))
spec = importlib.util.spec_from_file_location('local_worker', ROOT / 'workers/media/local_worker.py')
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


class LocalWorkerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs = worker.LocalJobs(Path(self.tmp.name) / 'queue.sqlite')
        self.payload = {'source': 'source.mp4', 'model': 'model', 'topic': '主题'}

    def test_analyze_result_is_persisted_and_other_kind_untouched(self):
        other = self.jobs.create('preview', {})
        job = self.jobs.create('analyze', self.payload)
        with patch.object(worker, 'analyze', return_value={'candidates': []}):
            self.assertTrue(worker.run_one(self.jobs))
        self.assertEqual(self.jobs.get(job)['result'], {'candidates': []})
        self.assertEqual(self.jobs.get(other)['state'], 'QUEUED')
        self.assertFalse(worker.run_one(self.jobs))

    def test_stopped_acknowledgement_retries_transient_database_error(self):
        job = self.jobs.create('analyze', self.payload)
        original = self.jobs.acknowledge_stopped
        calls = []
        def acknowledge(job_id, token):
            calls.append((job_id, token))
            if len(calls) < 3:
                raise sqlite3.OperationalError('database is locked')
            return original(job_id, token)
        with patch.object(worker, 'analyze', return_value={'candidates': []}), \
             patch.object(self.jobs, 'acknowledge_stopped', side_effect=acknowledge), \
             patch.object(worker.time, 'sleep') as sleep:
            self.assertTrue(worker.run_one(self.jobs))
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleep.call_count, 2)
        with self.jobs.connect() as db:
            execution = db.execute('SELECT stopped_at FROM job_executions WHERE job_id=?', (job,)).fetchone()
        self.assertIsNotNone(execution['stopped_at'])

    def test_persistent_acknowledgement_failure_leaves_cleanup_fenced(self):
        job = self.jobs.create('analyze', self.payload)
        with patch.object(worker, 'analyze', return_value={'candidates': []}), \
             patch.object(self.jobs, 'acknowledge_stopped', side_effect=sqlite3.OperationalError('database is locked')) as ack, \
             patch.object(worker.time, 'sleep'), self.assertLogs(level='ERROR'):
            self.assertTrue(worker.run_one(self.jobs))
        self.assertEqual(ack.call_count, 3)
        with self.jobs.connect() as db:
            execution = db.execute('SELECT stopped_at FROM job_executions WHERE job_id=?', (job,)).fetchone()
        self.assertIsNone(execution['stopped_at'])

    def test_analysis_reordering_is_enabled_only_for_opted_in_job(self):
        class Ranker:
            def rank(self, request):
                return [item['id'] for item in request['windows']]
        ranker = Ranker()
        first = self.jobs.create('analyze', self.payload)
        with patch.object(worker, 'configured_reranker', return_value=ranker) as configured, \
             patch.object(worker, 'analyze', return_value={'candidates': []}) as analyze:
            worker.run_one(self.jobs)
            configured.assert_not_called()
            self.assertIsNone(analyze.call_args.kwargs['reorder'])
        second = self.jobs.create('analyze', {**self.payload, 'useLocalModel': True})
        with patch.object(worker, 'configured_reranker', return_value=ranker) as configured, \
             patch.object(worker, 'analyze', return_value={'candidates': []}) as analyze:
            worker.run_one(self.jobs)
            configured.assert_called_once()
            self.assertEqual(analyze.call_args.kwargs['reorder'], ranker.rank)
        self.assertEqual(self.jobs.get(first)['state'], 'SUCCEEDED')
        self.assertEqual(self.jobs.get(second)['state'], 'SUCCEEDED')

    def test_failure_and_cancel_do_not_publish_result(self):
        job = self.jobs.create('analyze', self.payload)
        with patch.object(worker, 'analyze', side_effect=ValueError('secret path')):
            worker.run_one(self.jobs)
        self.assertEqual(self.jobs.get(job)['result'], {'stage': 'worker'})
        self.assertEqual(self.jobs.get(job)['state'], 'FAILED')
        job = self.jobs.create('analyze', self.payload)
        def cancel(*args, **kwargs):
            self.jobs.cancel(job)
            return {'candidates': ['late']}
        with patch.object(worker, 'analyze', side_effect=cancel):
            worker.run_one(self.jobs)
        self.assertEqual(self.jobs.get(job)['state'], 'CANCELLED')
        self.assertIsNone(self.jobs.get(job)['result'])

    def test_cancel_is_observed_during_analysis(self):
        import time
        job = self.jobs.create('analyze', self.payload)
        observed = []
        def analyze(*args, **kwargs):
            self.jobs.cancel(job)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                try:
                    kwargs['check_cancel']()
                except RuntimeError:
                    observed.append(True)
                    raise
                time.sleep(0.02)
            self.fail('Cancellation was not observed')
        with patch.object(worker, 'analyze', side_effect=analyze):
            worker.run_one(self.jobs, lease_seconds=2, heartbeat_seconds=0.05)
        self.assertEqual(observed, [True])
        self.assertEqual(self.jobs.get(job)['state'], 'CANCELLED')

    def test_timeout_is_requeued(self):
        job = self.jobs.create('analyze', self.payload)
        with patch.object(worker, 'analyze', side_effect=worker.AnalysisError('extract_audio', subprocess.TimeoutExpired('ffmpeg', 1))):
            worker.run_one(self.jobs)
        self.assertEqual(self.jobs.get(job)['state'], 'QUEUED')
        self.assertEqual(self.jobs.get(job)['result'], {'stage': 'extract_audio'})
        self.assertIsNone(self.jobs.claim())

    def test_watch_loop_waits_for_work_and_stops_after_current_job(self):
        stop = threading.Event()
        calls = []
        def run(jobs, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                stop.set()
                return True
            return False
        with patch.object(worker, 'run_one', side_effect=run):
            worker.run_loop(self.jobs, stop, poll_seconds=0.001)
        self.assertEqual(len(calls), 2)

    def test_watch_loop_rejects_invalid_interval(self):
        with self.assertRaises(ValueError):
            worker.run_loop(self.jobs, threading.Event(), 0)

    def test_cleanup_runs_while_worker_is_busy_and_preserves_completed_upload(self):
        uploads = worker.LocalUploads(Path(self.tmp.name) / 'uploads')
        data = b'test'
        expired = uploads.create(len(data), hashlib.sha256(data).hexdigest())
        uploads.append(expired, 0, data[:2])
        complete = uploads.create(len(data), hashlib.sha256(data).hexdigest())
        uploads.append(complete, 0, data)
        uploads.finish(complete)
        with uploads.connect() as db:
            db.execute('UPDATE uploads SET expires_at=unixepoch()-1 WHERE id=?', (expired,))
        stop, busy, release, cleaned = (threading.Event() for _ in range(4))
        original_cleanup = uploads.cleanup_expired
        def cleanup():
            original_cleanup()
            cleaned.set()
        def long_job(*args, **kwargs):
            busy.set()
            release.wait(3)
            return True
        with patch.object(worker, 'run_one', side_effect=long_job), patch.object(uploads, 'cleanup_expired', side_effect=cleanup):
            runner = threading.Thread(target=worker.run_loop, args=(self.jobs, stop))
            cleaner = threading.Thread(target=worker.cleanup_loop, args=(uploads, stop, 60))
            try:
                runner.start()
                self.assertTrue(busy.wait(3))
                cleaner.start()
                self.assertTrue(cleaned.wait(3))
                self.assertFalse(uploads._path(expired).exists())
                self.assertEqual(uploads.completed_path(complete).read_bytes(), data)
                self.assertTrue(runner.is_alive())
            finally:
                stop.set()
                release.set()
                runner.join(3)
                if cleaner.ident is not None:
                    cleaner.join(3)
        self.assertFalse(runner.is_alive())
        self.assertFalse(cleaner.is_alive())

    def test_cleanup_retries_after_transient_error(self):
        stop = threading.Event()
        calls = []
        def cleanup():
            calls.append(1)
            if len(calls) == 1:
                raise OSError('temporary failure')
            stop.set()
        uploads = worker.LocalUploads(Path(self.tmp.name) / 'uploads')
        with patch.object(uploads, 'cleanup_expired', side_effect=cleanup), self.assertLogs(level='ERROR'):
            worker.cleanup_loop(uploads, stop, 0.001)
        self.assertEqual(len(calls), 2)

    def test_preview_published_only_after_success_and_not_after_cancel(self):
        artifacts = Path(self.tmp.name) / 'artifacts'
        payload = {'source': 'source.mp4', 'document': {}, 'projectId': 'p', 'revision': 1,
                   'renderVersion': worker.RENDER_VERSION}
        job = self.jobs.create('preview', payload)
        def render(source, output, document, quality, on_stage=None, attempt_id=None, check_cancel=None):
            self.assertEqual(output.stem, attempt_id)
            on_stage('render')
            output.write_bytes(b'preview')
            on_stage('verify')
        with patch.object(worker, 'render_verified', side_effect=render):
            self.assertTrue(worker.run_one(self.jobs, artifact_dir=artifacts))
        result = self.jobs.get(job)
        self.assertEqual(result['state'], 'SUCCEEDED')
        self.assertEqual(result['result']['renderVersion'], worker.RENDER_VERSION)
        self.assertEqual((artifacts / result['result']['artifact']).read_bytes(), b'preview')
        other = self.jobs.create('preview', payload)
        def cancel_render(source, output, document, quality, on_stage=None, attempt_id=None, check_cancel=None):
            on_stage('render')
            output.write_bytes(b'late')
            self.jobs.cancel(other)
            on_stage('verify')
        with patch.object(worker, 'render_verified', side_effect=cancel_render):
            self.assertTrue(worker.run_one(self.jobs, artifact_dir=artifacts))
        self.assertEqual(self.jobs.get(other)['state'], 'CANCELLED')
        self.assertEqual(len(list(artifacts.glob('*.mp4'))), 1)

    def test_cancel_running_preview_stops_child_and_does_not_publish(self):
        import time
        from cancellable_process import run_cancellable
        folder = Path(self.tmp.name)
        ready = folder / 'ready'
        artifacts = folder / 'artifacts'
        payload = {'source': 'source.mp4', 'document': {}, 'projectId': 'p', 'revision': 1,
                   'renderVersion': worker.RENDER_VERSION}
        job = self.jobs.create('preview', payload)
        def render(source, output, document, quality, on_stage=None, attempt_id=None, check_cancel=None):
            on_stage('render')
            run_cancellable([sys.executable, '-c',
                             'import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch(); time.sleep(30)',
                             str(ready)], check_cancel=check_cancel)
            output.write_bytes(b'late')
        with patch.object(worker, 'render_verified', side_effect=render):
            thread = threading.Thread(target=worker.run_one,
                                      args=(self.jobs,), kwargs={'lease_seconds': 3, 'heartbeat_seconds': 0.05,
                                                                 'artifact_dir': artifacts})
            thread.start()
            deadline = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            try:
                self.assertTrue(ready.exists())
                self.assertTrue(self.jobs.cancel(job))
            finally:
                self.jobs.cancel(job)
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.jobs.get(job)['state'], 'CANCELLED')
        self.assertEqual(list(artifacts.glob('*.mp4')), [])

    def test_preview_worker_renders_real_media(self):
        folder = Path(self.tmp.name)
        source = folder / 'source.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=s=160x90:r=1:d=21',
                        '-f', 'lavfi', '-i', 'sine=duration=21', '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
        document = {'edit': {'source': {'inMs': 0, 'outMs': 20000}, 'layout': 'contain', 'captions': []}}
        job = self.jobs.create('preview', {'source': str(source), 'document': document, 'projectId': 'p',
                                           'revision': 1, 'renderVersion': worker.RENDER_VERSION})
        worker.run_one(self.jobs, artifact_dir=folder / 'artifacts')
        result = self.jobs.get(job)
        self.assertEqual(result['state'], 'SUCCEEDED')
        self.assertEqual(result['result']['renderVersion'], worker.RENDER_VERSION)
        self.assertTrue((folder / 'artifacts' / result['result']['artifact']).is_file())

    def test_export_uses_export_profile(self):
        folder = Path(self.tmp.name)
        job = self.jobs.create('export', {'source': 'source.mp4', 'document': {}, 'projectId': 'p',
                                          'revision': 1, 'renderVersion': worker.RENDER_VERSION})
        def render(source, output, document, quality, on_stage=None, attempt_id=None, check_cancel=None):
            on_stage('render')
            self.assertEqual(quality, 'export')
            output.write_bytes(b'export')
            on_stage('verify')
        with patch.object(worker, 'render_verified', side_effect=render):
            worker.run_one(self.jobs, artifact_dir=folder / 'artifacts')
        result = self.jobs.get(job)
        self.assertEqual(result['state'], 'SUCCEEDED')
        self.assertEqual(result['result']['renderVersion'], worker.RENDER_VERSION)

    def test_worker_rejects_payloads_with_other_or_missing_render_version(self):
        artifacts = Path(self.tmp.name) / 'artifacts'
        for kind in ('preview', 'export'):
            for version in (None, 'portrait-v1', 'portrait-v2'):
                payload = {'source': 'source.mp4', 'document': {}, 'projectId': 'p', 'revision': 1}
                if version is not None:
                    payload['renderVersion'] = version
                job = self.jobs.create(kind, payload)
                with patch.object(worker, 'render_verified') as render:
                    self.assertTrue(worker.run_one(self.jobs, artifact_dir=artifacts))
                    render.assert_not_called()
                result = self.jobs.get(job)
                self.assertEqual(result['state'], 'FAILED')
                self.assertEqual(result['result'], {'stage': 'render', 'code': 'RENDER_VERSION_MISMATCH'})
