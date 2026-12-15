import importlib.util
import tempfile
import subprocess
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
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
        def run(jobs):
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
