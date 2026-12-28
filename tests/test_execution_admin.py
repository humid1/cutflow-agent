import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/api'))
from local_jobs import LocalJobs
from local_revisions import LocalRevisions
from instance_identity import bind, components


class ExecutionAdminTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs = LocalJobs(Path(self.tmp.name) / 'jobs.sqlite')
        self.projects = LocalRevisions(Path(self.tmp.name) / 'projects.sqlite')
        identity = bind(components(projects=self.projects.database, jobs=self.jobs.database))
        env = patch.dict(os.environ, {'CUTFLOW_INSTANCE_ID': identity, 'CUTFLOW_RECOVERY_ID': ''})
        env.start()
        self.addCleanup(env.stop)

    def cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'workers/media/execution_admin.py'),
                               str(self.jobs.database), *args],
                              cwd=ROOT, capture_output=True, text=True, encoding='utf-8', timeout=15)

    def test_project_scope_tracks_shared_source_and_fails_closed_on_inconsistent_metadata(self):
        revisions = self.projects
        owner, other = 'a' * 32, 'b' * 32
        upload = 'c' * 32
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '私密原话'}]
        first = revisions.create(sentences, [], 45000, '', upload_id=upload, owner_id=owner)
        second = revisions.create(sentences, [], 45000, '', upload_id=upload, owner_id=owner)
        project_job = self.jobs.create('preview', {'projectId': first['id']}, owner_id=owner)
        self.jobs.claim(kind='preview')
        upload_job = self.jobs.create('analyze', {'uploadId': upload}, owner_id=owner)
        self.jobs.claim(kind='analyze')
        other_job = self.jobs.create('export', {'projectId': 'f' * 32}, owner_id=other)
        self.jobs.claim(kind='export')
        revisions.begin_deletion(first['id'], owner_id=owner)
        result = self.cli('list-project', str(revisions.database), first['id'])
        self.assertEqual(result.returncode, 0, result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report['scope'], 'project_only')
        self.assertEqual([item['jobId'] for item in report['executions']], [project_job])
        self.assertNotIn(upload, result.stdout)
        self.assertNotIn(other_job, result.stdout)
        self.assertNotIn('私密原话', result.stdout)
        revisions.begin_deletion(second['id'], owner_id=owner)
        report = json.loads(self.cli('list-project', str(revisions.database), first['id']).stdout)
        self.assertEqual(report['scope'], 'project_and_retired_upload')
        self.assertEqual({item['jobId'] for item in report['executions']}, {project_job, upload_job})
        foreign = self.jobs.create('preview', {'projectId': first['id']}, owner_id=other)
        refused = self.cli('list-project', str(revisions.database), first['id'])
        self.assertEqual(json.loads(refused.stdout)['error'], 'CONSISTENCY_REVIEW')
        self.assertNotIn(foreign, refused.stdout)
        self.assertEqual(self.jobs.get(foreign, other)['state'], 'QUEUED')
        with self.jobs.connect() as db:
            db.execute('DELETE FROM jobs WHERE id=?', (foreign,))
            db.execute('UPDATE jobs SET payload=? WHERE id=?', ('{bad', other_job))
        refused = self.cli('list-project', str(revisions.database), first['id'])
        self.assertEqual(json.loads(refused.stdout)['error'], 'JOB_METADATA_UNVERIFIABLE')
        self.assertEqual(refused.returncode, 1)

    def test_project_scope_refuses_untracked_or_orphan_execution_without_mutation(self):
        revisions = self.projects
        project = revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        revisions.begin_deletion(project['id'])
        job = self.jobs.create('preview', {'projectId': project['id']})
        with self.jobs.connect() as db:
            db.execute("UPDATE jobs SET state='RUNNING', token='untracked' WHERE id=?", (job,))
        result = self.cli('list-project', str(revisions.database), project['id'])
        self.assertEqual(json.loads(result.stdout)['error'], 'JOB_EXECUTIONS_UNVERIFIABLE')
        with self.jobs.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM job_executions').fetchone()[0], 0)
            db.execute("UPDATE jobs SET state='QUEUED', token=NULL WHERE id=?", (job,))
            db.execute("INSERT INTO job_executions (job_id, token) VALUES (?, 'orphan')", ('f' * 32,))
        result = self.cli('list-project', str(revisions.database), project['id'])
        self.assertEqual(json.loads(result.stdout)['error'], 'JOB_EXECUTIONS_UNVERIFIABLE')
        with self.jobs.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM job_executions WHERE token='orphan'").fetchone()[0], 1)

    def test_list_and_confirm_stopped_only_after_lease_expires(self):
        job = self.jobs.create('preview', {'projectId': 'c' * 32})
        claim = self.jobs.claim(kind='preview')
        listed = self.cli('list')
        self.assertEqual(listed.returncode, 0, listed.stderr)
        items = json.loads(listed.stdout)['executions']
        self.assertEqual([(item['jobId'], item['token'], item['activeLease']) for item in items],
                         [(job, claim['token'], True)])
        refused = self.cli('confirm-stopped', job, claim['token'], '--projects-db', str(self.projects.database))
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(json.loads(refused.stdout)['error'], 'EXECUTION_ACTIVE')
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET lease_until=unixepoch()-1 WHERE id=?', (job,))
        confirmed = self.cli('confirm-stopped', job, claim['token'], '--projects-db', str(self.projects.database))
        self.assertEqual(confirmed.returncode, 0, confirmed.stdout)
        self.assertTrue(json.loads(confirmed.stdout)['confirmed'])
        again = self.cli('confirm-stopped', job, claim['token'], '--projects-db', str(self.projects.database))
        self.assertEqual(again.returncode, 0)
        self.assertFalse(json.loads(again.stdout)['confirmed'])
        self.assertEqual(json.loads(self.cli('list').stdout), {'executions': []})
        missing = self.cli('confirm-stopped', job, 'missing', '--projects-db', str(self.projects.database))
        self.assertEqual(missing.returncode, 1)
        self.assertEqual(json.loads(missing.stdout)['error'], 'EXECUTION_NOT_FOUND')

    def test_stdin_token_is_redacted_and_preserves_confirmation_barriers(self):
        job = self.jobs.create('preview', {'projectId': 'c' * 32})
        claim = self.jobs.claim(kind='preview')
        token = claim['token']
        command = [sys.executable, str(ROOT / 'workers/media/execution_admin.py'), str(self.jobs.database),
                   'confirm-stopped', job, '--token-stdin', '--projects-db', str(self.projects.database)]
        def invoke(value, extra=()):
            return subprocess.run([*command, *extra], input=value, cwd=ROOT, capture_output=True,
                                  text=True, encoding='utf-8', timeout=15)
        active = invoke(token + '\n')
        self.assertEqual(json.loads(active.stdout)['error'], 'EXECUTION_ACTIVE')
        self.assertNotIn(token, active.stdout + active.stderr)
        for bad in ('', 'a' * 129, token + '\nextra\n', token + '\x85', token + '\u2028'):
            result = invoke(bad)
            self.assertEqual(json.loads(result.stdout)['error'], 'TOKEN_INPUT_INVALID')
            self.assertNotIn(token, result.stdout + result.stderr)
        both = invoke(token, [token])
        self.assertEqual(json.loads(both.stdout)['error'], 'TOKEN_SOURCE_INVALID')
        no_source = self.cli('confirm-stopped', job, '--projects-db', str(self.projects.database))
        self.assertEqual(json.loads(no_source.stdout)['error'], 'TOKEN_SOURCE_INVALID')
        wrong_instance = subprocess.run(command, input=token, cwd=ROOT, capture_output=True,
                                        text=True, encoding='utf-8', timeout=15,
                                        env={**os.environ, 'CUTFLOW_INSTANCE_ID': 'f' * 32})
        self.assertEqual(json.loads(wrong_instance.stdout)['error'], 'INSTANCE_CHANGED')
        self.assertNotIn(token, wrong_instance.stdout + wrong_instance.stderr)
        with self.jobs.connect() as db:
            self.assertIsNone(db.execute('SELECT stopped_at FROM job_executions WHERE job_id=?', (job,)).fetchone()[0])
            db.execute('UPDATE jobs SET lease_until=unixepoch()-1 WHERE id=?', (job,))
        wrong = invoke('wrong-token\n')
        self.assertEqual(json.loads(wrong.stdout)['error'], 'EXECUTION_NOT_FOUND')
        confirmed = invoke(token + '\n')
        self.assertEqual(confirmed.returncode, 0, confirmed.stdout)
        self.assertEqual(json.loads(confirmed.stdout), {'jobId': job, 'confirmed': True})
        self.assertNotIn(token, confirmed.stdout + confirmed.stderr)
        self.assertFalse(json.loads(invoke(token).stdout)['confirmed'])
        if shutil.which('pwsh'):
            env = {**os.environ, 'CUTFLOW_TEST_EXEC_TOKEN': token, 'CUTFLOW_TEST_EXEC_PY': sys.executable,
                   'CUTFLOW_TEST_EXEC_SCRIPT': str(ROOT / 'workers/media/execution_admin.py'),
                   'CUTFLOW_TEST_EXEC_JOBS': str(self.jobs.database), 'CUTFLOW_TEST_EXEC_PROJECTS': str(self.projects.database),
                   'CUTFLOW_TEST_EXEC_JOB': job}
            script = ('$env:CUTFLOW_TEST_EXEC_TOKEN | & $env:CUTFLOW_TEST_EXEC_PY $env:CUTFLOW_TEST_EXEC_SCRIPT '
                      '$env:CUTFLOW_TEST_EXEC_JOBS confirm-stopped $env:CUTFLOW_TEST_EXEC_JOB --token-stdin '
                      '--projects-db $env:CUTFLOW_TEST_EXEC_PROJECTS; exit $LASTEXITCODE')
            pipeline = subprocess.run(['pwsh', '-NoProfile', '-Command', script], cwd=ROOT,
                                      env=env, capture_output=True, timeout=20)
            self.assertEqual(pipeline.returncode, 0, pipeline.stderr)
            self.assertFalse(json.loads(pipeline.stdout.decode('utf-8'))['confirmed'])
            self.assertNotIn(token.encode('ascii'), pipeline.stdout + pipeline.stderr)

    def test_missing_or_wrong_database_is_rejected_without_creation_or_migration(self):
        root = Path(self.tmp.name)
        missing = root / 'missing.sqlite'
        wrong = root / 'other.sqlite'
        with closing(sqlite3.connect(wrong)) as db:
            db.execute('CREATE TABLE unrelated (id INTEGER)')
            db.commit()
        for path, expected in ((missing, 'DATABASE_NOT_FOUND'), (wrong, 'INVALID_JOBS_DATABASE')):
            for command in (['list'], ['confirm-stopped', 'a' * 32, 'token', '--projects-db', str(self.projects.database)]):
                result = subprocess.run([sys.executable, str(ROOT / 'workers/media/execution_admin.py'),
                                         str(path), *command], cwd=ROOT, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(json.loads(result.stdout)['error'], expected)
        self.assertFalse(missing.exists())
        with closing(sqlite3.connect(wrong)) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")], ['unrelated'])


if __name__ == '__main__':
    unittest.main()
