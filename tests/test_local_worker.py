import importlib.util
import tempfile
import subprocess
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

    def test_preview_published_only_after_success_and_not_after_cancel(self):
        artifacts = Path(self.tmp.name) / 'artifacts'
        payload = {'source': 'source.mp4', 'document': {}, 'projectId': 'p', 'revision': 1}
        job = self.jobs.create('preview', payload)
        def render(source, output, document, quality):
            output.write_bytes(b'preview')
        with patch.object(worker, 'render_verified', side_effect=render):
            self.assertTrue(worker.run_one(self.jobs, artifact_dir=artifacts))
        result = self.jobs.get(job)
        self.assertEqual(result['state'], 'SUCCEEDED')
        self.assertEqual((artifacts / result['result']['artifact']).read_bytes(), b'preview')
        other = self.jobs.create('preview', payload)
        def cancel_render(source, output, document, quality):
            output.write_bytes(b'late')
            self.jobs.cancel(other)
        with patch.object(worker, 'render_verified', side_effect=cancel_render):
            self.assertTrue(worker.run_one(self.jobs, artifact_dir=artifacts))
        self.assertEqual(self.jobs.get(other)['state'], 'CANCELLED')
        self.assertEqual(len(list(artifacts.glob('*.mp4'))), 1)

    def test_preview_worker_renders_real_media(self):
        folder = Path(self.tmp.name)
        source = folder / 'source.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=s=160x90:r=1:d=21',
                        '-f', 'lavfi', '-i', 'sine=duration=21', '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
        document = {'edit': {'source': {'inMs': 0, 'outMs': 20000}, 'layout': 'contain', 'captions': []}}
        job = self.jobs.create('preview', {'source': str(source), 'document': document, 'projectId': 'p', 'revision': 1})
        worker.run_one(self.jobs, artifact_dir=folder / 'artifacts')
        result = self.jobs.get(job)
        self.assertEqual(result['state'], 'SUCCEEDED')
        self.assertTrue((folder / 'artifacts' / result['result']['artifact']).is_file())

    def test_export_uses_export_profile(self):
        folder = Path(self.tmp.name)
        job = self.jobs.create('export', {'source': 'source.mp4', 'document': {}, 'projectId': 'p', 'revision': 1})
        def render(source, output, document, quality):
            self.assertEqual(quality, 'export')
            output.write_bytes(b'export')
        with patch.object(worker, 'render_verified', side_effect=render):
            worker.run_one(self.jobs, artifact_dir=folder / 'artifacts')
        self.assertEqual(self.jobs.get(job)['state'], 'SUCCEEDED')
