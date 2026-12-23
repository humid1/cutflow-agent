import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/api'))
from local_jobs import LocalJobs


class JobReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs = LocalJobs(Path(self.tmp.name) / 'jobs.sqlite')

    def cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'workers/media/job_report.py'),
                               str(self.jobs.database), *args],
                              cwd=ROOT, capture_output=True, text=True, timeout=15)

    def test_report_summarizes_states_durations_and_desensitized_failures(self):
        success = self.jobs.create('preview', {'projectId': 'p' * 32, 'topic': '私密主题'})
        claim = self.jobs.claim(kind='preview')
        self.assertTrue(self.jobs.finish(success, claim['token'], {'artifact': 'x.mp4'}))
        failed = self.jobs.create('analyze', {'topic': '私密主题', 'uploadId': 'u' * 32})
        claim = self.jobs.claim(kind='analyze')
        self.assertTrue(self.jobs.fail(failed, claim['token'], 'transcribe', code='NO_SPEECH'))
        cancelled = self.jobs.create('export', {'projectId': 'p' * 32})
        self.assertTrue(self.jobs.cancel(cancelled))
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET created=unixepoch()-20, finished_at=unixepoch()-10 WHERE id=?', (success,))
        report = self.cli()
        self.assertEqual(report.returncode, 0, report.stderr)
        payload = json.loads(report.stdout)
        self.assertEqual(payload['total'], 3)
        self.assertEqual(payload['byKind']['preview']['SUCCEEDED'], 1)
        self.assertEqual(payload['byKind']['analyze']['FAILED'], 1)
        self.assertEqual(payload['byKind']['export']['CANCELLED'], 1)
        self.assertEqual(payload['failures']['total'], 1)
        self.assertEqual(payload['failures']['byStage'], {'transcribe': 1})
        self.assertEqual(payload['failures']['byCode'], {'NO_SPEECH': 1})
        self.assertEqual(payload['durationsSeconds']['preview']['count'], 1)
        self.assertGreaterEqual(payload['durationsSeconds']['preview']['medianSeconds'], 10)
        self.assertGreaterEqual(payload['stageDurationsSeconds']['starting']['count'], 1)
        self.assertNotIn('私密主题', report.stdout)
        self.assertNotIn('u' * 32, report.stdout)

    def test_report_filters_recent_jobs_and_counts_unconfirmed_executions(self):
        old = self.jobs.create('preview', {'projectId': 'p' * 32})
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET created=unixepoch()-7200 WHERE id=?', (old,))
        recent = self.jobs.create('export', {'projectId': 'p' * 32})
        claim = self.jobs.claim(kind='export')
        self.assertEqual(claim['id'], recent)
        report = json.loads(self.cli('--since-hours', '1').stdout)
        self.assertEqual(report['total'], 1)
        self.assertEqual(report['unconfirmedExecutions'], 1)
        self.assertEqual(report['byKind']['export']['RUNNING'], 1)
        self.assertTrue(self.jobs.acknowledge_stopped(recent, claim['token']))
        self.assertEqual(json.loads(self.cli('--since-hours', '1').stdout)['unconfirmedExecutions'], 0)
        invalid = self.cli('--since-hours', '0')
        self.assertEqual(invalid.returncode, 1)
        self.assertEqual(json.loads(invalid.stdout)['error'], 'INVALID_SINCE_HOURS')
        missing = subprocess.run([sys.executable, str(ROOT / 'workers/media/job_report.py'),
                                  str(Path(self.tmp.name) / 'missing.sqlite')],
                                 cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(json.loads(missing.stdout)['error'], 'DATABASE_NOT_FOUND')


if __name__ == '__main__':
    unittest.main()
