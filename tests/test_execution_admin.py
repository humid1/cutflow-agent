import json
import hashlib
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
from local_uploads import LocalUploads
from instance_identity import bind, components
from workers.media.local_worker import cleanup_once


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

    def test_diagnose_project_explains_conflicts_without_changing_or_leaking_data(self):
        root = Path(self.tmp.name)
        uploads = LocalUploads(root / 'uploads')
        bind(components(self.projects.database, self.jobs.database, uploads.root))
        owner, other = 'a' * 32, 'b' * 32
        source = b'private-source-for-owner-a'
        upload = uploads.create(len(source), hashlib.sha256(source).hexdigest(), owner_id=owner)
        uploads.append(upload, 0, source, owner_id=owner)
        uploads.finish(upload, owner_id=owner)
        other_source = b'private-source-for-owner-b'
        other_upload = uploads.create(len(other_source), hashlib.sha256(other_source).hexdigest(), owner_id=other)
        uploads.append(other_upload, 0, other_source, owner_id=other)
        uploads.finish(other_upload, owner_id=other)
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '秘密原文'}]
        project = self.projects.create(sentences, [], 45000, '', upload_id=upload, owner_id=owner)
        shared = self.projects.create(sentences, [], 45000, '', upload_id=upload, owner_id=owner)
        other_project = self.projects.create(sentences, [], 45000, '', upload_id=other_upload, owner_id=other)
        self.projects.begin_deletion(project['id'], owner_id=owner)
        job = self.jobs.create('preview', {'projectId': project['id'], 'private': '秘密正文'}, owner_id=other)
        foreign = self.jobs.create('preview', {'projectId': other_project['id']}, owner_id=other)
        deep = self.jobs.create('preview', {'projectId': other_project['id']}, owner_id=other)
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET result=? WHERE id=?', (json.dumps({'projectId': other_project['id'],
                                                                         'artifact': '秘密文件名'}), job))
            db.execute('UPDATE jobs SET payload=? WHERE id=?', ('{bad', foreign))
            db.execute('UPDATE jobs SET payload=? WHERE id=?', ('[' * 1200 + '0' + ']' * 1200, deep))
            db.execute("INSERT INTO job_executions (job_id, token) VALUES (?,?)", ('f' * 32, 'private-token'))
        def snapshot():
            result = []
            for path in (self.projects.database, self.jobs.database, uploads.db):
                with closing(sqlite3.connect(path)) as db:
                    result.append(tuple(db.iterdump()))
            return result
        before = snapshot()
        args = ('diagnose-project', str(self.projects.database), project['id'], '--uploads-db', str(uploads.db))
        proc = self.cli(*args)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        report = json.loads(proc.stdout)
        self.assertEqual(report['status'], 'review')
        self.assertEqual(report['activeUploadReferences'], 1)
        self.assertEqual(report['unattributedMalformedJobs'], 2)
        self.assertEqual(report['unconfirmedOrphanExecutions'], 1)
        self.assertEqual(report['jobs'][0]['jobId'], job)
        self.assertEqual(report['jobs'][0]['scope'], 'project')
        self.assertEqual(set(report['jobs'][0]['issues']),
                         {'JOB_OWNER_MISMATCH', 'JOB_PROJECT_REFERENCE_CONFLICT', 'JOB_ARTIFACT_INVALID'})
        for secret in (owner, other, upload, other_upload, foreign, deep, '秘密原文', '秘密正文', '秘密文件名', 'private-token'):
            self.assertNotIn(secret, proc.stdout + proc.stderr)
        self.assertEqual(snapshot(), before)
        self.assertEqual(json.loads(self.cli(*args, '--limit', '0').stdout)['error'], 'INVALID_LIMIT')
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET owner_id=?, result=NULL WHERE id=?', (owner, job))
            db.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps({'projectId': other_project['id']}), foreign))
            db.execute('UPDATE jobs SET payload=? WHERE id=?', (json.dumps({'projectId': other_project['id']}), deep))
            db.execute('DELETE FROM job_executions WHERE job_id=?', ('f' * 32,))
        artifacts = root / 'artifacts'
        artifacts.mkdir()
        cleanup_once(uploads, self.jobs, artifacts, self.projects)
        self.assertEqual(self.projects.get_project(shared['id'], owner)['id'], shared['id'])
        self.assertEqual(uploads.completed_path(upload, owner).read_bytes(), source)
        self.assertEqual(uploads.completed_path(other_upload, other).read_bytes(), other_source)
        self.assertEqual(self.projects.get_project(other_project['id'], other)['id'], other_project['id'])

    def test_diagnose_retired_shared_source_and_retry_after_confirmed_stop(self):
        root = Path(self.tmp.name)
        uploads = LocalUploads(root / 'uploads')
        bind(components(self.projects.database, self.jobs.database, uploads.root))
        owner, other = 'a' * 32, 'b' * 32
        data, other_data = b'shared-private-source', b'other-private-source'
        def uploaded(content, account):
            upload = uploads.create(len(content), hashlib.sha256(content).hexdigest(), owner_id=account)
            uploads.append(upload, 0, content, owner_id=account)
            uploads.finish(upload, owner_id=account)
            return upload
        upload, other_upload = uploaded(data, owner), uploaded(other_data, other)
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}]
        first = self.projects.create(sentences, [], 45000, '', upload_id=upload, owner_id=owner)
        second = self.projects.create(sentences, [], 45000, '', upload_id=upload, owner_id=owner)
        other_project = self.projects.create(sentences, [], 45000, '', upload_id=other_upload, owner_id=other)
        self.projects.begin_deletion(first['id'], owner_id=owner)
        with self.projects.connect() as db:
            db.execute('INSERT INTO retiring_uploads (upload_id, retired_at) VALUES (?,unixepoch())', (upload,))
        args = ('diagnose-project', str(self.projects.database), first['id'], '--uploads-db', str(uploads.db))
        report = json.loads(self.cli(*args).stdout)
        self.assertIn('UPLOAD_ACTIVE_RETIREMENT_CONFLICT', report['projectIssues'])
        self.assertFalse(report['retiredUploadPending'])
        self.assertEqual(uploads.completed_path(upload, owner).read_bytes(), data)
        with self.projects.connect() as db:
            db.execute('DELETE FROM retiring_uploads WHERE upload_id=?', (upload,))
        self.projects.begin_deletion(second['id'], owner_id=owner)
        with uploads.connect() as db:
            db.execute('UPDATE uploads SET owner_id=? WHERE id=?', (other, upload))
        job = self.jobs.create('analyze', {'uploadId': upload, 'projectId': first['id']}, owner_id=other)
        claim = self.jobs.claim(kind='analyze')
        proc = self.cli(*args)
        report = json.loads(proc.stdout)
        self.assertTrue(report['retiredUploadPending'])
        self.assertIn('UPLOAD_OWNER_MISMATCH', report['projectIssues'])
        self.assertEqual(report['jobs'][0]['jobId'], job)
        self.assertEqual(report['jobs'][0]['scope'], 'project_and_retired_upload')
        self.assertIn('JOB_OWNER_MISMATCH', report['jobs'][0]['issues'])
        self.assertIn('UPLOAD_JOB_SCOPE_INVALID', report['jobs'][0]['issues'])
        self.assertEqual(report['jobs'][0]['unconfirmedExecutions'], 1)
        self.assertNotIn(claim['token'], proc.stdout + proc.stderr)
        artifacts = root / 'artifacts'
        artifacts.mkdir()
        cleanup_once(uploads, self.jobs, artifacts, self.projects)
        self.assertTrue((uploads.root / (upload + '.bin')).exists())
        self.assertEqual(uploads.completed_path(other_upload, other).read_bytes(), other_data)
        with uploads.connect() as db:
            db.execute('UPDATE uploads SET owner_id=? WHERE id=?', (owner, upload))
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET owner_id=?, payload=? WHERE id=?',
                       (owner, json.dumps({'uploadId': upload}), job))
        self.assertTrue(self.jobs.acknowledge_stopped(job, claim['token']))
        cleanup_once(uploads, self.jobs, artifacts, self.projects)
        self.assertFalse((uploads.root / (upload + '.bin')).exists())
        self.assertEqual(uploads.completed_path(other_upload, other).read_bytes(), other_data)
        self.assertEqual(self.projects.get_project(other_project['id'], other)['id'], other_project['id'])
        wrong = LocalUploads(root / 'other-uploads')
        bind(components(uploads=wrong.root))
        refused = self.cli('diagnose-project', str(self.projects.database), first['id'], '--uploads-db', str(wrong.db))
        self.assertEqual(json.loads(refused.stdout)['error'], 'INSTANCE_MISMATCH')

    def test_diagnose_project_truncates_and_redacts_invalid_identifiers(self):
        root = Path(self.tmp.name)
        uploads = LocalUploads(root / 'uploads')
        bind(components(self.projects.database, self.jobs.database, uploads.root))
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}]
        project = self.projects.create(sentences, [], 45000, '')
        active = self.projects.create(sentences, [], 45000, '')
        invalid = self.jobs.create('preview', {'projectId': project['id']}, owner_id='a' * 32)
        self.jobs.create('preview', {'projectId': project['id']}, owner_id='a' * 32)
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET id=? WHERE id=?', ('0-secret-invalid', invalid))
        self.projects.begin_deletion(project['id'])
        args = ('diagnose-project', str(self.projects.database), project['id'], '--uploads-db', str(uploads.db), '--limit', '1')
        proc = self.cli(*args)
        result = json.loads(proc.stdout)
        self.assertTrue(result['truncated'])
        self.assertEqual(result['affectedJobCount'], 2)
        self.assertIsNone(result['jobs'][0]['jobId'])
        self.assertIn('JOB_ID_INVALID', result['jobs'][0]['issues'])
        self.assertNotIn('0-secret-invalid', proc.stdout + proc.stderr)
        not_pending = self.cli('diagnose-project', str(self.projects.database), active['id'], '--uploads-db', str(uploads.db))
        self.assertEqual(json.loads(not_pending.stdout)['error'], 'PROJECT_NOT_PENDING')
        wrong_name = self.cli('diagnose-project', str(self.projects.database), project['id'], '--uploads-db', str(root / 'wrong.sqlite'))
        self.assertEqual(json.loads(wrong_name.stdout)['error'], 'INVALID_UPLOAD_DATABASE')
        invalid_project = self.cli('diagnose-project', str(self.projects.database), '../private', '--uploads-db', str(uploads.db))
        self.assertEqual(json.loads(invalid_project.stdout)['error'], 'INVALID_PROJECT')
        self.assertNotIn('../private', invalid_project.stdout + invalid_project.stderr)

    def test_diagnose_project_reports_missing_retirement_and_conflicting_reference_owners(self):
        root = Path(self.tmp.name)
        uploads = LocalUploads(root / 'uploads')
        bind(components(self.projects.database, self.jobs.database, uploads.root))
        owner, other = 'a' * 32, 'b' * 32
        data = b'private-source'
        upload = uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=owner)
        uploads.append(upload, 0, data, owner_id=owner)
        uploads.finish(upload, owner_id=owner)
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}]
        first = self.projects.create(sentences, [], 45000, '', upload_id=upload, owner_id=owner)
        second = self.projects.create(sentences, [], 45000, '', upload_id=upload, owner_id=other)
        self.projects.begin_deletion(first['id'], owner_id=owner)
        self.projects.begin_deletion(second['id'], owner_id=other)
        args = ('diagnose-project', str(self.projects.database), first['id'], '--uploads-db', str(uploads.db))
        result = self.cli(*args)
        self.assertIn('UPLOAD_REFERENCE_OWNER_MISMATCH', json.loads(result.stdout)['projectIssues'])
        self.assertNotIn(other, result.stdout + result.stderr)
        self.assertEqual(uploads.completed_path(upload, owner).read_bytes(), data)
        with self.projects.connect() as db:
            db.execute('DELETE FROM retiring_uploads WHERE upload_id=?', (upload,))
        result = self.cli(*args)
        self.assertIn('UPLOAD_RETIREMENT_MISSING', json.loads(result.stdout)['projectIssues'])
        self.assertTrue((uploads.root / (upload + '.bin')).is_file())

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
