import hashlib
import json
import os
import subprocess
import sys
import tempfile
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
import local_worker


class CleanupReportTest(unittest.TestCase):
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
        return subprocess.run([sys.executable, str(ROOT / 'workers/media/cleanup_report.py'), *args],
                              cwd=ROOT, capture_output=True, text=True, encoding='utf-8', timeout=15,
                              env={**os.environ, 'PYTHONIOENCODING': 'cp1252'})

    def make_project(self):
        data = b'private original video'
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest())
        self.uploads.append(upload, 0, data)
        self.uploads.finish(upload)
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '私密原话'}]
        project = self.revisions.create(sentences, [], 45000, '', topic='私密主题', upload_id=upload)
        return upload, project

    def test_report_shows_blockers_and_residual_review_without_private_content(self):
        upload, project = self.make_project()
        job = self.jobs.create('preview', {'projectId': project['id']})
        self.jobs.claim(kind='preview')
        self.assertTrue(self.revisions.begin_deletion(project['id']))
        blocked = self.cli(str(self.projects_db), '--jobs-db', str(self.jobs_db))
        self.assertEqual(blocked.returncode, 0, blocked.stdout)
        report = json.loads(blocked.stdout)
        self.assertEqual(report['totalDeleting'], 1)
        self.assertEqual(report['byState'], {'CLEANING': 1})
        self.assertEqual(report['byBlocker'], {'UNCONFIRMED_EXECUTION': 1})
        self.assertEqual(report['deletions'][0]['id'], project['id'])
        self.assertGreaterEqual(report['oldestAgeSeconds'], 0)
        self.assertNotIn('私密主题', blocked.stdout)
        self.assertNotIn('私密原话', blocked.stdout)
        self.assertNotIn(upload, blocked.stdout)
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        still = json.loads(self.cli(str(self.projects_db), '--jobs-db', str(self.jobs_db)).stdout)
        self.assertEqual(still['byState'], {'CLEANING': 1})
        self.assertEqual(still['byBlocker'], {'UNCONFIRMED_EXECUTION': 1})
        self.assertEqual(still['byLastAttempt'], {'UNCONFIRMED_EXECUTION': 1})
        self.assertEqual(still['deletions'][0]['lastAttempt']['reason'], 'UNCONFIRMED_EXECUTION')
        self.assertNotIn(upload, json.dumps(still))
        with self.jobs.connect() as db:
            token = db.execute('SELECT token FROM job_executions WHERE job_id=?', (job,)).fetchone()[0]
        self.assertTrue(self.jobs.acknowledge_stopped(job, token))
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        residual = json.loads(self.cli(str(self.projects_db), '--jobs-db', str(self.jobs_db)).stdout)
        self.assertEqual(residual['byState'], {'RESIDUAL_REVIEW': 1})
        self.assertEqual(residual['byBlocker'], {})
        self.assertEqual(residual['byLastAttempt'], {})

    def test_missing_jobs_database_reports_diagnostic_blocker_and_validates_limit(self):
        _, project = self.make_project()
        self.assertTrue(self.revisions.begin_deletion(project['id']))
        report = json.loads(self.cli(str(self.projects_db)).stdout)
        self.assertEqual(report['byBlocker'], {'DIAGNOSTICS_UNAVAILABLE': 1})
        missing = json.loads(self.cli(str(self.projects_db), '--jobs-db', str(self.root / 'missing.sqlite')).stdout)
        self.assertEqual(missing['byBlocker'], {'DIAGNOSTICS_UNAVAILABLE': 1})
        invalid = self.cli(str(self.projects_db), '--limit', '0')
        self.assertEqual(invalid.returncode, 1)
        self.assertEqual(json.loads(invalid.stdout)['error'], 'INVALID_LIMIT')
        missing_db = self.cli(str(self.root / 'missing.sqlite'))
        self.assertEqual(missing_db.returncode, 1)
        self.assertEqual(json.loads(missing_db.stdout)['error'], 'DATABASE_NOT_FOUND')

    def test_report_works_with_legacy_missing_observation_table(self):
        _, project = self.make_project()
        self.revisions.begin_deletion(project['id'])
        with self.revisions.connect() as db:
            db.execute('DROP TABLE project_cleanup_observations')
        result = self.cli(str(self.projects_db), '--jobs-db', str(self.jobs_db))
        self.assertEqual(result.returncode, 0, result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report['byLastAttempt'], {})
        self.assertNotIn('lastAttempt', report['deletions'][0])

    def test_unattributable_jobs_or_orphan_execution_make_diagnostics_unavailable(self):
        _, project = self.make_project()
        self.revisions.begin_deletion(project['id'])
        job = self.jobs.create('preview', {'projectId': project['id']})
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET payload=? WHERE id=?', ('{broken', job))
        report = json.loads(self.cli(str(self.projects_db), '--jobs-db', str(self.jobs_db)).stdout)
        self.assertEqual(report['byBlocker'], {'DIAGNOSTICS_UNAVAILABLE': 1})
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps({'projectId': project['id']}), job))
            db.execute("INSERT INTO job_executions (job_id, token) VALUES (?, 'orphan')", ('f' * 32,))
        report = json.loads(self.cli(str(self.projects_db), '--jobs-db', str(self.jobs_db)).stdout)
        self.assertEqual(report['byBlocker'], {'DIAGNOSTICS_UNAVAILABLE': 1})


if __name__ == '__main__':
    unittest.main()
