import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/api'))
sys.path.insert(0, str(ROOT / 'workers/media'))
from local_jobs import LocalJobs
from local_revisions import LocalRevisions
from local_uploads import LocalUploads
from instance_identity import bind, components


class ProjectCostReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.projects_db = self.root / 'projects.sqlite'
        self.jobs_db = self.root / 'jobs.sqlite'
        self.artifacts = self.root / 'artifacts'
        self.artifacts.mkdir()
        self.revisions = LocalRevisions(self.projects_db)
        self.jobs = LocalJobs(self.jobs_db)
        self.uploads = LocalUploads(self.root / 'uploads')
        identity = bind(components(self.projects_db, self.jobs_db, self.uploads.root, self.artifacts))
        env = patch.dict(os.environ, {'CUTFLOW_INSTANCE_ID': identity, 'CUTFLOW_RECOVERY_ID': ''})
        env.start()
        self.addCleanup(env.stop)

    def cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'workers/media/project_cost_report.py'), *args],
                              cwd=ROOT, capture_output=True, text=True, timeout=15)

    def make_project(self, key, upload_id=None, topic='私密主题'):
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '私密原话'}]
        return self.revisions.create(sentences, [], 45000, '', topic=topic, upload_id=upload_id, request_key=key)

    def test_report_aggregates_attempt_seconds_and_storage_without_private_data(self):
        data = b'x' * 4096
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest())
        self.uploads.append(upload, 0, data)
        self.uploads.finish(upload)
        project = self.make_project('cost-p1', upload)
        other = self.make_project('cost-p2', upload, topic='另一私密主题')

        preview = self.jobs.create('preview', {'projectId': project['id'], 'topic': '私密主题'})
        first = self.jobs.claim(kind='preview')
        self.assertTrue(self.jobs.fail(preview, first['token'], 'render', retryable=True))
        with self.jobs.connect() as db:
            now = db.execute('SELECT unixepoch()').fetchone()[0]
            db.execute('UPDATE job_attempts SET started_at=?, finished_at=? WHERE job_id=? AND attempt=1',
                       (now - 100, now - 88, preview))
            db.execute('UPDATE jobs SET available_at=0 WHERE id=?', (preview,))
        second = self.jobs.claim(kind='preview')
        self.assertTrue(self.jobs.finish(preview, second['token'], {'artifact': 'placeholder'}))
        artifact_name = f"{preview}-{second['token']}.mp4"
        with self.jobs.connect() as db:
            db.execute("UPDATE job_attempts SET finished_at=started_at+30 WHERE job_id=? AND attempt=2", (preview,))
            db.execute("UPDATE jobs SET result=? WHERE id=?", (json.dumps({'artifact': artifact_name}), preview))
        (self.artifacts / artifact_name).write_bytes(b'y' * 8192)

        # Unrelated project job should not be counted for `project`.
        other_job = self.jobs.create('export', {'projectId': other['id']})
        self.jobs.cancel(other_job)

        proc = self.cli(str(self.projects_db), '--jobs-db', str(self.jobs_db),
                        '--uploads-dir', str(self.uploads.root), '--artifacts-dir', str(self.artifacts))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        by_id = {item['id']: item for item in report['projects']}
        target = by_id[project['id']]
        self.assertTrue(report['jobsDiagnosticsAvailable'])
        self.assertEqual(target['jobCount'], 1)
        self.assertEqual(target['computeSeconds'], 42)  # 12 + 30 active attempt seconds, queue excluded
        self.assertEqual(target['artifactBytes'], 8192)
        self.assertEqual(target['sourceBytes'], len(data))
        self.assertTrue(target['sourceShared'])
        self.assertEqual(report['totals']['sharedSourceBytes'], len(data) * 2)
        self.assertEqual(report['totals']['unsharedSourceBytes'], 0)
        self.assertEqual(report['totals']['computeSeconds'], 42)
        self.assertNotIn('私密主题', proc.stdout)
        self.assertNotIn('私密原话', proc.stdout)
        self.assertNotIn(str(self.root), proc.stdout)

    def test_validates_options_and_handles_missing_jobs_database(self):
        self.make_project('cost-only')
        ok = json.loads(self.cli(str(self.projects_db)).stdout)
        self.assertFalse(ok['jobsDiagnosticsAvailable'])
        self.assertEqual(ok['totals']['projects'], 1)
        for extra, code in ((['--limit', '0'], 'INVALID_LIMIT'), (['--since-hours', '-1'], 'INVALID_SINCE_HOURS')):
            proc = self.cli(str(self.projects_db), *extra)
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(json.loads(proc.stdout)['error'], code)


if __name__ == '__main__':
    unittest.main()
