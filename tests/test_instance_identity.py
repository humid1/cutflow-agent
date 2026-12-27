import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/api'))
sys.path.insert(0, str(ROOT / 'workers/media'))
from instance_identity import InstanceError, MARKER, bind, components, verify, verify_expected
from local_jobs import LocalJobs
from local_revisions import LocalRevisions
from local_uploads import LocalUploads
from auth_store import AuthStore
import storage_admin
import local_worker


class InstanceIdentityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = patch.dict(os.environ, {'CUTFLOW_RECOVERY_ID': ''})
        env.start()
        self.addCleanup(env.stop)

    def paths(self, name):
        root = self.root / name
        return {'projects': root / 'projects.sqlite', 'jobs': root / 'jobs.sqlite',
                'uploads': root / 'uploads', 'artifacts': root / 'artifacts', 'auth': root / 'auth.sqlite'}

    def command(self, action, paths, *extra):
        args = [sys.executable, str(ROOT / 'workers/media/instance_admin.py'), action]
        for role, path in paths.items():
            args.extend(('--' + role, str(path)))
        return subprocess.run([*args, *extra], cwd=ROOT, capture_output=True, timeout=20)

    def create(self, name):
        paths = self.paths(name)
        result = self.command('create', paths, '--confirm')
        self.assertEqual(result.returncode, 0, result.stdout.decode('utf-8', 'replace'))
        return paths

    @staticmethod
    def items(paths):
        return components(paths['projects'], paths['jobs'], paths['uploads'], paths['artifacts'], paths['auth'])

    def test_create_check_and_refuse_rebinding_or_nonempty_create(self):
        a, b = self.create('a'), self.create('b')
        before_a, before_b = verify(self.items(a)), verify(self.items(b))
        self.assertNotEqual(before_a, before_b)
        checked = self.command('check', a)
        self.assertEqual(json.loads(checked.stdout)['instanceId'], before_a)
        mixed = {**a, 'jobs': b['jobs']}
        denied = self.command('bind', mixed, '--confirm')
        self.assertEqual(json.loads(denied.stdout)['error'], 'INSTANCE_MISMATCH')
        self.assertEqual(verify(self.items(a)), before_a)
        self.assertEqual(verify(self.items(b)), before_b)
        denied = self.command('create', a, '--confirm')
        self.assertEqual(json.loads(denied.stdout)['error'], 'INSTANCE_PATH_NOT_EMPTY')
        self.assertEqual(verify(self.items(a)), before_a)
        denied = self.command('bind', a)
        self.assertEqual(json.loads(denied.stdout)['error'], 'CONFIRMATION_REQUIRED')

    def test_existing_data_requires_explicit_binding_and_survives_migration(self):
        paths = self.paths('legacy')
        paths['projects'].parent.mkdir()
        projects = LocalRevisions(paths['projects'])
        LocalJobs(paths['jobs'])
        LocalUploads(paths['uploads'])
        AuthStore(paths['auth'])
        paths['artifacts'].mkdir()
        project = projects.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '保留的原话'}], [], 45000, '')
        self.assertEqual(json.loads(self.command('check', paths).stdout)['error'], 'INSTANCE_UNBOUND')
        self.assertEqual(json.loads(self.command('bind', paths).stdout)['error'], 'CONFIRMATION_REQUIRED')
        self.assertFalse((paths['artifacts'] / MARKER).exists())
        result = self.command('bind', paths, '--confirm')
        self.assertEqual(result.returncode, 0, result.stdout.decode('utf-8', 'replace'))
        self.assertEqual(self.command('check', paths).returncode, 0)
        self.assertIn('保留的原话', str(projects.get_project(project['id'])))

    def test_worker_and_api_reject_each_mixed_role_without_changing_pending_data(self):
        a, b = self.create('a'), self.create('b')
        expected = verify(self.items(a))
        revisions = LocalRevisions(a['projects'])
        project = revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '私密'}], [], 45000, '')
        revisions.begin_deletion(project['id'])
        for role in ('jobs', 'uploads', 'artifacts'):
            mixed = {**a, role: b[role]}
            args = [sys.executable, str(ROOT / 'workers/media/local_worker.py'), str(mixed['jobs']),
                    '--projects', str(mixed['projects']), '--uploads', str(mixed['uploads']),
                    '--artifacts', str(mixed['artifacts'])]
            result = subprocess.run(args, cwd=ROOT, capture_output=True, timeout=20,
                                    env={**os.environ, 'CUTFLOW_INSTANCE_ID': expected})
            self.assertNotEqual(result.returncode, 0, role)
            self.assertIn(b'INSTANCE_MISMATCH', result.stderr)
            self.assertTrue(revisions.project_needs_scrub(project['id']))
        for role in ('projects', 'jobs', 'uploads', 'artifacts', 'auth'):
            mixed = {**a, role: b[role]}
            env = {key: value for key, value in os.environ.items() if not key.startswith('CUTFLOW_')}
            env.update({f'CUTFLOW_{key}': str(mixed[role_name]) for key, role_name in
                        [('LOCAL_DB', 'projects'), ('JOBS_DB', 'jobs'), ('UPLOAD_DIR', 'uploads'),
                         ('ARTIFACT_DIR', 'artifacts'), ('AUTH_DB', 'auth')]})
            env['CUTFLOW_INSTANCE_ID'] = expected
            result = subprocess.run([sys.executable, '-c', 'import apps.api.main'], cwd=ROOT,
                                    env=env, capture_output=True, timeout=20)
            self.assertNotEqual(result.returncode, 0, role)
            self.assertIn(b'INSTANCE_MISMATCH', result.stderr)
            self.assertTrue(revisions.project_needs_scrub(project['id']))

    def test_explicit_anchor_rejects_an_entire_wrong_instance(self):
        a, b = self.create('a'), self.create('b')
        expected = verify(self.items(a))
        self.assertNotEqual(expected, verify(self.items(b)))
        env = {key: value for key, value in os.environ.items() if not key.startswith('CUTFLOW_')}
        env.update({'CUTFLOW_INSTANCE_ID': expected, 'CUTFLOW_LOCAL_DB': str(b['projects']),
                    'CUTFLOW_JOBS_DB': str(b['jobs']), 'CUTFLOW_UPLOAD_DIR': str(b['uploads']),
                    'CUTFLOW_ARTIFACT_DIR': str(b['artifacts']), 'CUTFLOW_AUTH_DB': str(b['auth'])})
        api = subprocess.run([sys.executable, '-c', 'import apps.api.main'], cwd=ROOT, env=env,
                             capture_output=True, timeout=20)
        self.assertNotEqual(api.returncode, 0)
        self.assertIn(b'INSTANCE_CHANGED', api.stderr)
        worker = subprocess.run([sys.executable, str(ROOT / 'workers/media/local_worker.py'), str(b['jobs']),
                                 '--projects', str(b['projects']), '--uploads', str(b['uploads']),
                                 '--artifacts', str(b['artifacts'])], cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertNotEqual(worker.returncode, 0)
        self.assertIn(b'INSTANCE_CHANGED', worker.stderr)
        check = self.command('check', b, '--expected-id', expected)
        self.assertEqual(json.loads(check.stdout)['error'], 'INSTANCE_CHANGED')
        compact = subprocess.run([sys.executable, str(ROOT / 'workers/media/storage_admin.py'), 'compact',
                                  str(b['projects']), str(b['jobs']), '--confirm', '--instance-id', expected],
                                 cwd=ROOT, capture_output=True, timeout=20)
        self.assertEqual(json.loads(compact.stdout)['error'], 'INSTANCE_CHANGED')
        env.pop('CUTFLOW_INSTANCE_ID')
        api = subprocess.run([sys.executable, '-c', 'import apps.api.main'], cwd=ROOT, env=env,
                             capture_output=True, timeout=20)
        self.assertIn(b'INSTANCE_EXPECTED_ID_REQUIRED', api.stderr)

    def test_wrong_database_role_cannot_be_accepted_or_rebound(self):
        a = self.create('a')
        with closing(sqlite3.connect(a['projects'])) as db:
            db.execute("UPDATE cutflow_instance_identity SET role='jobs'")
            db.commit()
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_MARKER_INVALID'):
            verify(self.items(a))
        denied = self.command('bind', a, '--confirm')
        self.assertEqual(json.loads(denied.stdout)['error'], 'INSTANCE_MARKER_INVALID')
        with closing(sqlite3.connect(a['projects'])) as db:
            self.assertEqual(db.execute('SELECT role FROM cutflow_instance_identity').fetchone()[0], 'jobs')

    def test_duplicate_marker_fields_and_overlapping_directories_are_rejected(self):
        a = self.create('a')
        identity = verify(self.items(a))
        marker = a['artifacts'] / MARKER
        marker.write_text('{"instanceId":"' + identity + '","instanceId":"' + identity +
                          '","role":"artifacts","version":1}', encoding='utf-8')
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_MARKER_INVALID'):
            verify(self.items(a))
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_PATH_CONFLICT'):
            verify(components(a['projects'], a['jobs'], a['uploads'], a['uploads'] / 'nested', a['auth']))

    def test_verification_and_compaction_refuse_mixed_sources(self):
        a, b = self.create('a'), self.create('b')
        expected = verify(self.items(a))
        revisions = LocalRevisions(a['projects'])
        project = revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        revisions.begin_deletion(project['id'])
        self.assertTrue(revisions.scrub_project_data(project['id']))
        good = storage_admin.verify_project(a['projects'], project['id'], a['jobs'], a['uploads'] / 'uploads.sqlite',
                                            artifacts=a['artifacts'], instance_id=expected)
        self.assertTrue(good['knownDataCleared'], good)
        for role in ('jobs', 'uploads', 'artifacts'):
            mixed = {**a, role: b[role]}
            with patch.object(storage_admin, '_open_readonly', side_effect=AssertionError('must not scan mismatched data')):
                report = storage_admin.verify_project(a['projects'], project['id'], mixed['jobs'],
                                                      mixed['uploads'] / 'uploads.sqlite', artifacts=mixed['artifacts'], instance_id=expected)
            self.assertIsNone(report['knownDataCleared'], report)
            self.assertIsNone(report['checkedDataClear'])
            self.assertIsNone(report['project'])
            self.assertIn('instance_identity_unverified', report['unverifiedChecks'])
        cli = subprocess.run([sys.executable, str(ROOT / 'workers/media/storage_admin.py'), 'verify-project',
                              str(a['projects']), project['id'], '--jobs-db', str(b['jobs']),
                              '--artifacts', str(a['artifacts']), '--require-clear', '--instance-id', expected],
                             cwd=ROOT, capture_output=True, timeout=20)
        self.assertEqual(cli.returncode, 1)
        self.assertIsNone(json.loads(cli.stdout.decode('utf-8'))['knownDataCleared'])
        before = [path.stat().st_mtime_ns for path in (a['projects'], b['jobs'])]
        proc = subprocess.run([sys.executable, str(ROOT / 'workers/media/storage_admin.py'), 'compact',
                               str(a['projects']), str(b['jobs']), '--confirm', '--instance-id', expected], cwd=ROOT, capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(json.loads(proc.stdout)['error'], 'INSTANCE_MISMATCH')
        self.assertEqual(before, [path.stat().st_mtime_ns for path in (a['projects'], b['jobs'])])

    def test_destructive_admin_and_cost_report_reject_cross_instance_inputs(self):
        a, b = self.create('a'), self.create('b')
        env = {**os.environ, 'CUTFLOW_INSTANCE_ID': verify(self.items(a))}
        jobs = LocalJobs(a['jobs'])
        job = jobs.create('preview', {'projectId': 'c' * 32})
        claim = jobs.claim(kind='preview')
        jobs.cancel(job)
        result = subprocess.run([sys.executable, str(ROOT / 'workers/media/execution_admin.py'), str(a['jobs']),
                                 'confirm-stopped', job, claim['token'], '--projects-db', str(b['projects'])],
                                cwd=ROOT, capture_output=True, timeout=20, env=env)
        self.assertEqual(json.loads(result.stdout)['error'], 'INSTANCE_MISMATCH')
        with jobs.connect() as db:
            self.assertIsNone(db.execute('SELECT stopped_at FROM job_executions WHERE job_id=?', (job,)).fetchone()[0])
        old = b['artifacts'] / '.cutflow-render-old'
        old.mkdir()
        (old / 'candidate.mp4').write_bytes(b'private')
        result = subprocess.run([sys.executable, str(ROOT / 'workers/media/artifact_admin.py'), str(b['artifacts']),
                                 'remove', old.name, '--confirm', '--min-age-hours', '0', '--projects-db', str(a['projects'])],
                                cwd=ROOT, capture_output=True, timeout=20, env=env)
        self.assertEqual(json.loads(result.stdout)['error'], 'INSTANCE_MISMATCH')
        self.assertTrue(old.exists())
        result = subprocess.run([sys.executable, str(ROOT / 'workers/media/project_cost_report.py'), str(a['projects']),
                                 '--jobs-db', str(b['jobs'])], cwd=ROOT, capture_output=True, timeout=20, env=env)
        self.assertEqual(json.loads(result.stdout)['error'], 'INSTANCE_MISMATCH')

    def test_unbound_legacy_verification_cannot_claim_clear(self):
        root = self.root / 'legacy'
        root.mkdir()
        projects = LocalRevisions(root / 'projects.sqlite')
        jobs = LocalJobs(root / 'jobs.sqlite')
        artifacts = root / 'artifacts'
        artifacts.mkdir()
        project = projects.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        projects.begin_deletion(project['id'])
        projects.scrub_project_data(project['id'])
        report = storage_admin.verify_project(projects.database, project['id'], jobs.database, artifacts=artifacts, instance_id='a' * 32)
        self.assertIsNone(report['knownDataCleared'])
        self.assertIn('instance_identity_unverified', report['unverifiedChecks'])

    def test_verification_requires_independent_expected_id_even_for_consistent_stores(self):
        a = self.create('a')
        revisions = LocalRevisions(a['projects'])
        project = revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        revisions.begin_deletion(project['id'])
        revisions.scrub_project_data(project['id'])
        with patch.dict(os.environ, {'CUTFLOW_INSTANCE_ID': ''}), \
             patch.object(storage_admin, '_open_readonly', side_effect=AssertionError('must not scan without anchor')):
            report = storage_admin.verify_project(a['projects'], project['id'], a['jobs'], artifacts=a['artifacts'])
        self.assertIsNone(report['knownDataCleared'])
        self.assertIsNone(report['checkedDataClear'])
        self.assertIn('instance_identity_unverified', report['unverifiedChecks'])

    def test_interrupted_binding_can_resume_without_changing_identity(self):
        root = self.root / 'legacy'
        root.mkdir()
        projects, jobs, uploads, artifacts = root / 'projects.sqlite', root / 'jobs.sqlite', root / 'uploads', root / 'artifacts'
        LocalRevisions(projects)
        LocalJobs(jobs)
        LocalUploads(uploads)
        artifacts.mkdir()
        script = '''
import os, sys
from pathlib import Path
from instance_identity import bind, components, MARKER
root = Path(sys.argv[1])
original = Path.open
def interrupted(path, *args, **kwargs):
    if path.name == MARKER:
        os._exit(73)
    return original(path, *args, **kwargs)
Path.open = interrupted
bind(components(root / 'projects.sqlite', root / 'jobs.sqlite', root / 'uploads', root / 'artifacts'))
'''
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'apps/api')}
        result = subprocess.run([sys.executable, '-c', script, str(root)], cwd=ROOT, env=env, timeout=20)
        self.assertEqual(result.returncode, 73)
        partial = components(projects, jobs, uploads, artifacts)
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_UNBOUND'):
            verify(partial)
        anchored = verify(components(projects=projects, jobs=jobs))
        self.assertEqual(bind(partial), anchored)
        self.assertEqual(verify(partial), anchored)

    def test_partial_directory_marker_is_not_silently_replaced(self):
        root = self.root / 'legacy'
        root.mkdir()
        projects, jobs, uploads, artifacts = root / 'projects.sqlite', root / 'jobs.sqlite', root / 'uploads', root / 'artifacts'
        LocalRevisions(projects)
        LocalJobs(jobs)
        LocalUploads(uploads)
        artifacts.mkdir()
        items = components(projects, jobs, uploads, artifacts)
        original_open = Path.open
        def interrupted(path, *args, **kwargs):
            if path.name == MARKER and args and args[0] == 'xb':
                with original_open(path, 'xb') as handle:
                    handle.write(b'{')
                raise OSError('injected write failure')
            return original_open(path, *args, **kwargs)
        with patch.object(Path, 'open', interrupted), self.assertRaisesRegex(InstanceError, 'INSTANCE_BIND_FAILED'):
            bind(items)
        partial_marker = uploads / MARKER
        self.assertEqual(partial_marker.read_bytes(), b'{')
        anchored = verify(components(projects=projects, jobs=jobs))
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_MARKER_INVALID'):
            bind(items)
        self.assertEqual(partial_marker.read_bytes(), b'{')
        # The fixture proves this is the interrupted marker; real operators must independently verify and back up first.
        partial_marker.unlink()
        self.assertEqual(bind(items), anchored)

    def test_damaged_marker_blocks_cleanup_and_can_be_restored(self):
        a = self.create('a')
        revisions = LocalRevisions(a['projects'])
        jobs = LocalJobs(a['jobs'])
        uploads = LocalUploads(a['uploads'])
        project = revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        revisions.begin_deletion(project['id'])
        marker = a['artifacts'] / MARKER
        original = marker.read_bytes()
        marker.write_bytes(b'{broken')
        guard = lambda: verify(self.items(a))
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_MARKER_INVALID'):
            local_worker.cleanup_once(uploads, jobs, a['artifacts'], revisions, guard)
        self.assertTrue(revisions.project_needs_scrub(project['id']))
        denied = self.command('bind', a, '--confirm')
        self.assertEqual(json.loads(denied.stdout)['error'], 'INSTANCE_MARKER_INVALID')
        self.assertEqual(marker.read_bytes(), b'{broken')
        marker.write_bytes(original)
        local_worker.cleanup_once(uploads, jobs, a['artifacts'], revisions, guard)
        self.assertFalse(revisions.project_needs_scrub(project['id']))

    def test_running_worker_stops_after_directory_marker_changes_then_recovers(self):
        a, b = self.create('a'), self.create('b')
        revisions = LocalRevisions(a['projects'])
        project = revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        args = [sys.executable, str(ROOT / 'workers/media/local_worker.py'), str(a['jobs']),
                '--projects', str(a['projects']), '--uploads', str(a['uploads']),
                '--artifacts', str(a['artifacts']), '--watch', '--poll-seconds', '0.1', '--cleanup-seconds', '0.1']
        env = {**os.environ, 'CUTFLOW_INSTANCE_ID': verify(self.items(a))}
        process = subprocess.Popen(args, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        try:
            time.sleep(1)
            self.assertIsNone(process.poll())
            marker = a['artifacts'] / MARKER
            original = marker.read_bytes()
            marker.write_bytes((b['artifacts'] / MARKER).read_bytes())
            revisions.begin_deletion(project['id'])
            _, error = process.communicate(timeout=15)
            self.assertIn(b'Instance storage check failed', error)
            self.assertTrue(revisions.project_needs_scrub(project['id']))
            marker.write_bytes(original)
            result = subprocess.run(args[:-5], cwd=ROOT, capture_output=True, timeout=20, env=env)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
            self.assertFalse(revisions.project_needs_scrub(project['id']))
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=10)

    def test_inflight_job_is_not_acknowledged_after_identity_loss(self):
        a, b = self.create('a'), self.create('b')
        expected = verify(self.items(a))
        jobs = LocalJobs(a['jobs'])
        job = jobs.create('analyze', {'source': 'input', 'model': 'model', 'topic': 'private'})
        marker = a['artifacts'] / MARKER
        original = marker.read_bytes()
        def lose_identity(*args, **kwargs):
            marker.write_bytes((b['artifacts'] / MARKER).read_bytes())
            return {'transcript': 'late'}
        with patch.object(local_worker, 'analyze', side_effect=lose_identity):
            self.assertTrue(local_worker.run_one(jobs, artifact_dir=a['artifacts'],
                                                 instance_guard=lambda: verify_expected(self.items(a), expected)))
        self.assertEqual(jobs.get(job)['state'], 'RUNNING')
        with jobs.connect() as db:
            execution = db.execute('SELECT stopped_at FROM job_executions WHERE job_id=?', (job,)).fetchone()
        self.assertIsNone(execution['stopped_at'])
        marker.write_bytes(original)
        self.assertEqual(len(jobs.unconfirmed_executions()), 1)

    def test_api_rechecks_identity_before_serving_after_marker_swap(self):
        from fastapi.testclient import TestClient
        from apps.api import main as api
        a, b = self.create('a'), self.create('b')
        revisions = LocalRevisions(a['projects'])
        with patch.object(api, '_instance_items', self.items(a)), \
             patch.object(api, '_instance_id', verify(self.items(a))), \
             patch.object(api, '_instance_recovery_id', None), \
             patch.object(api.app.state, 'revisions', revisions), \
             patch.object(api.app.state, 'auth', None):
            with TestClient(api.app) as client:
                self.assertEqual(client.get('/api/local/projects').status_code, 200)
                (a['artifacts'] / MARKER).write_bytes((b['artifacts'] / MARKER).read_bytes())
                response = client.get('/api/local/projects')
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()['detail']['code'], 'INSTANCE_STORAGE_UNAVAILABLE')
                other_id = verify(self.items(b))
                for database in (a['projects'], a['jobs'], a['uploads'] / 'uploads.sqlite', a['auth']):
                    with closing(sqlite3.connect(database)) as db:
                        db.execute('UPDATE cutflow_instance_identity SET instance_id=?', (other_id,))
                        db.commit()
                (a['uploads'] / MARKER).write_bytes((b['uploads'] / MARKER).read_bytes())
                self.assertEqual(verify(self.items(a)), other_id)
                self.assertEqual(client.get('/api/local/projects').status_code, 503)


if __name__ == '__main__':
    unittest.main()
