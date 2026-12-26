import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/api'))
from local_jobs import LocalJobs


class ExecutionAdminTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs = LocalJobs(Path(self.tmp.name) / 'jobs.sqlite')

    def cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'workers/media/execution_admin.py'),
                               str(self.jobs.database), *args],
                              cwd=ROOT, capture_output=True, text=True, timeout=15)

    def test_list_and_confirm_stopped_only_after_lease_expires(self):
        job = self.jobs.create('preview', {'projectId': 'c' * 32})
        claim = self.jobs.claim(kind='preview')
        listed = self.cli('list')
        self.assertEqual(listed.returncode, 0, listed.stderr)
        items = json.loads(listed.stdout)['executions']
        self.assertEqual([(item['jobId'], item['token'], item['activeLease']) for item in items],
                         [(job, claim['token'], True)])
        refused = self.cli('confirm-stopped', job, claim['token'])
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(json.loads(refused.stdout)['error'], 'EXECUTION_ACTIVE')
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET lease_until=unixepoch()-1 WHERE id=?', (job,))
        confirmed = self.cli('confirm-stopped', job, claim['token'])
        self.assertEqual(confirmed.returncode, 0, confirmed.stdout)
        self.assertTrue(json.loads(confirmed.stdout)['confirmed'])
        again = self.cli('confirm-stopped', job, claim['token'])
        self.assertEqual(again.returncode, 0)
        self.assertFalse(json.loads(again.stdout)['confirmed'])
        self.assertEqual(json.loads(self.cli('list').stdout), {'executions': []})
        missing = self.cli('confirm-stopped', job, 'missing')
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(json.loads(missing.stdout)['error'], 'EXECUTION_NOT_FOUND')

    def test_missing_or_wrong_database_is_rejected_without_creation_or_migration(self):
        root = Path(self.tmp.name)
        missing = root / 'missing.sqlite'
        wrong = root / 'other.sqlite'
        with closing(sqlite3.connect(wrong)) as db:
            db.execute('CREATE TABLE unrelated (id INTEGER)')
            db.commit()
        for path, expected in ((missing, 'DATABASE_NOT_FOUND'), (wrong, 'INVALID_JOBS_DATABASE')):
            for command in (['list'], ['confirm-stopped', 'a' * 32, 'token']):
                result = subprocess.run([sys.executable, str(ROOT / 'workers/media/execution_admin.py'),
                                         str(path), *command], cwd=ROOT, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(json.loads(result.stdout)['error'], expected)
        self.assertFalse(missing.exists())
        with closing(sqlite3.connect(wrong)) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")], ['unrelated'])


if __name__ == '__main__':
    unittest.main()
