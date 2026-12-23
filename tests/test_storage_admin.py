import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/api'))
sys.path.insert(0, str(ROOT / 'workers/media'))
from local_jobs import LocalJobs
from local_revisions import LocalRevisions
from local_uploads import LocalUploads
import local_worker


class StorageAdminTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.projects_db = self.root / 'projects.sqlite'
        self.jobs_db = self.root / 'jobs.sqlite'
        self.uploads_db = self.root / 'uploads' / 'uploads.sqlite'
        self.artifacts = self.root / 'artifacts'
        self.artifacts.mkdir()
        self.revisions = LocalRevisions(self.projects_db)
        self.jobs = LocalJobs(self.jobs_db)
        self.uploads = LocalUploads(self.uploads_db.parent)

    def cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'workers/media/storage_admin.py'), *args],
                              cwd=ROOT, capture_output=True, text=True, timeout=15)

    def test_verify_reports_residuals_and_clear_after_cleanup(self):
        data = b'private original video'
        upload = self.uploads.create(len(data), __import__('hashlib').sha256(data).hexdigest())
        self.uploads.append(upload, 0, data)
        self.uploads.finish(upload)
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '私密原话'}]
        project = self.revisions.create(sentences, [], 45000, '', upload_id=upload)
        job = self.jobs.create('preview', {'projectId': project['id']})
        self.assertTrue(self.jobs.cancel(job))
        (self.artifacts / f'{job}-{"a" * 32}.mp4').write_bytes(b'video')
        self.assertTrue(self.revisions.begin_deletion(project['id']))
        before = self.cli('verify-project', str(self.projects_db), project['id'],
                          '--jobs-db', str(self.jobs_db), '--uploads-db', str(self.uploads_db),
                          '--upload-id', upload, '--artifacts', str(self.artifacts))
        self.assertEqual(before.returncode, 0, before.stdout)
        report = json.loads(before.stdout)
        self.assertFalse(report['knownDataCleared'])
        self.assertIn('project_data', report['knownResiduals'])
        self.assertIn('project_jobs', report['knownResiduals'])
        self.assertIn('upload_data', report['knownResiduals'])
        self.assertIn('artifact_files', report['knownResiduals'])
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        after = self.cli('verify-project', str(self.projects_db), project['id'],
                         '--jobs-db', str(self.jobs_db), '--uploads-db', str(self.uploads_db),
                         '--upload-id', upload, '--artifacts', str(self.artifacts))
        self.assertEqual(after.returncode, 0, after.stdout)
        report = json.loads(after.stdout)
        self.assertTrue(report['knownDataCleared'], report)
        self.assertEqual(report['knownResiduals'], [])
        sidecar = Path(str(self.projects_db) + '-wal')
        sidecar.write_bytes(b'wal')
        flagged = json.loads(self.cli('verify-project', str(self.projects_db), project['id']).stdout)
        self.assertIn('sqlite_sidecar_files', flagged['knownResiduals'])
        self.assertEqual(flagged['auxiliaryFiles'][0]['path'], sidecar.name)
        invalid = self.cli('verify-project', str(self.projects_db), '../bad')
        self.assertEqual(invalid.returncode, 1)
        self.assertEqual(json.loads(invalid.stdout)['error'], 'INVALID_PROJECT')
        missing = self.cli('verify-project', str(self.root / 'missing.sqlite'), project['id'])
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(json.loads(missing.stdout)['error'], 'DATABASE_NOT_FOUND')

    def test_compact_requires_confirmation_and_checks_integrity(self):
        self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        refused = self.cli('compact', str(self.projects_db))
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(json.loads(refused.stdout)['error'], 'CONFIRMATION_REQUIRED')
        result = self.cli('compact', str(self.projects_db), '--confirm')
        self.assertEqual(result.returncode, 0, result.stdout)
        payload = json.loads(result.stdout)['databases'][0]
        self.assertEqual(payload['integrity'], 'ok')
        db = sqlite3.connect(self.projects_db)
        try:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        finally:
            db.close()


if __name__ == '__main__':
    unittest.main()
