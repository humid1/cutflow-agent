import hashlib
import json
import os
import shutil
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
from auth_store import AuthStore
from instance_identity import (InstanceError, MARKER, RECOVERY_MARKER, RESTORE_SENTINEL,
                               bind, components, verify_expected)
from local_jobs import LocalJobs
from local_revisions import LocalRevisions
from local_uploads import LocalUploads, UploadError
from backup_admin import (BACKUP_SENTINEL, BackupError, create_backup, inspect_backup, restore_backup, verify_restored)
import backup_admin
import storage_admin


class BackupAdminTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.live = self.root / 'live'
        self.live.mkdir()
        self.artifacts = self.live / 'artifacts'
        self.artifacts.mkdir()
        self.projects = LocalRevisions(self.live / 'projects.sqlite')
        self.jobs = LocalJobs(self.live / 'jobs.sqlite')
        self.uploads = LocalUploads(self.live / 'uploads')
        self.auth = AuthStore(self.live / 'auth.sqlite')
        self.items = components(self.projects.database, self.jobs.database, self.uploads.root, self.artifacts, self.auth.database)
        self.instance_id = bind(self.items)
        data = b'first-private-source'
        self.upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest())
        self.uploads.append(self.upload, 0, data)
        self.source = self.uploads.finish(self.upload)
        self.project = self.projects.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '私密原话'}],
                                            [], 45000, '', upload_id=self.upload)

    def create(self, name):
        return create_backup(self.root / name, self.projects.database, self.jobs.database, self.uploads.root,
                             self.artifacts, self.auth.database, self.instance_id, None, True)

    def inspect(self, name, anchor):
        return inspect_backup(self.root / name, anchor['backupId'], anchor['manifestSha256'], self.instance_id)

    def restore(self, name, destination, anchor):
        result = restore_backup(self.root / name, self.root / destination, anchor['backupId'],
                                anchor['manifestSha256'], self.instance_id, True)
        verify_restored(self.root / destination, anchor['backupId'], self.instance_id,
                        result['recoveryId'], result['restoredManifestSha256'], True)
        return result

    @staticmethod
    def restored_items(root):
        return components(root / 'projects.sqlite', root / 'jobs.sqlite', root / 'uploads',
                          root / 'artifacts', root / 'auth.sqlite')

    @staticmethod
    def downgrade_recovery_policy(root, has_auth):
        databases = [root / 'projects.sqlite', root / 'jobs.sqlite', root / 'uploads' / 'uploads.sqlite']
        if has_auth:
            databases.append(root / 'auth.sqlite')
        for path in databases:
            with closing(sqlite3.connect(path)) as db:
                db.execute('UPDATE cutflow_recovery_identity SET version=1, requires_auth=NULL')
                db.commit()
        for role in ('uploads', 'artifacts'):
            path = root / role / RECOVERY_MARKER
            data = json.loads(path.read_text(encoding='utf-8'))
            data.pop('requiresAuth')
            data['version'] = 1
            path.write_text(json.dumps(data, separators=(',', ':')), encoding='utf-8')

    def test_backup_checks_job_subject_ownership_and_allows_missing_targets(self):
        owner_a, owner_b = self.auth.create_account(), self.auth.create_account()
        media = b'owner-a-source'
        upload = self.uploads.create(len(media), hashlib.sha256(media).hexdigest(), owner_id=owner_a)
        self.uploads.append(upload, 0, media, owner_id=owner_a)
        self.uploads.finish(upload, owner_id=owner_a)
        project = self.projects.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '账号甲'}],
                                       [], 45000, '', upload_id=upload, owner_id=owner_a)
        shared = self.projects.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '共享素材'}],
                                      [], 45000, '', upload_id=upload, owner_id=owner_a)
        valid = self.jobs.create('preview', {'projectId': project['id']}, owner_id=owner_a)
        self.jobs.create('preview', {'projectId': shared['id']}, owner_id=owner_a)
        self.jobs.create('analyze', {'uploadId': upload}, owner_id=owner_a)
        self.jobs.create('preview', {'projectId': self.project['id']})
        self.jobs.create('preview', {'projectId': 'f' * 32}, owner_id=owner_b)
        good = self.create('owned-good')
        self.assertEqual(self.inspect('owned-good', good)['backupId'], good['backupId'])

        cases = [
            ('project', 'preview', {'projectId': project['id']}, None, owner_b),
            ('upload', 'analyze', {'uploadId': upload}, None, owner_b),
            ('result', 'preview', {}, {'projectId': project['id']}, owner_b),
            ('legacy-job', 'preview', {'projectId': project['id']}, None, None),
            ('legacy-project', 'preview', {'projectId': self.project['id']}, None, owner_a),
        ]
        for name, kind, payload, result, owner in cases:
            with self.subTest(case=name):
                job = self.jobs.create(kind, payload, owner_id=owner)
                if result:
                    with self.jobs.connect() as db:
                        db.execute('UPDATE jobs SET result=? WHERE id=?', (json.dumps(result), job))
                with self.assertRaisesRegex(BackupError, '^BACKUP_JOB_OWNERSHIP_MISMATCH$'):
                    self.create('bad-' + name)
                self.assertTrue((self.root / ('bad-' + name) / BACKUP_SENTINEL).is_file())
                with self.jobs.connect() as db:
                    db.execute('DELETE FROM jobs WHERE id=?', (job,))
        recovered = self.create('after-owner-repair')
        self.restore('after-owner-repair', 'owner-restored', recovered)
        restored_jobs = LocalJobs(self.root / 'owner-restored' / 'jobs.sqlite')
        self.assertIsNotNone(restored_jobs.get(valid, owner_a))
        self.assertIsNone(restored_jobs.get(valid, owner_b))

    def test_confirmed_expired_execution_can_be_backed_up_and_restored(self):
        owner_a, owner_b = self.auth.create_account(), self.auth.create_account()
        sentences = [{'id': 's', 'startMs': 0, 'endMs': 45000, 'text': '私密原文'}]
        project_a = self.projects.create(sentences, [], 45000, '', owner_id=owner_a)
        project_b = self.projects.create(sentences, [], 45000, '', owner_id=owner_b)
        session = self.auth.redeem_invitation(self.auth.issue_invitation(owner_a))
        job_a = self.jobs.create('preview', {'projectId': project_a['id']}, owner_id=owner_a)
        claim = self.jobs.claim(kind='preview')
        job_b = self.jobs.create('export', {'projectId': project_b['id']}, owner_id=owner_b)
        unconfirmed = self.jobs.claim(kind='export')
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET lease_until=unixepoch()-1 WHERE id=?', (job_a,))
        self.assertTrue(self.jobs.confirm_execution_stopped(job_a, claim['token']))
        anchor = self.create('confirmed-running')
        self.assertEqual(anchor['unconfirmedExecutions'], 1)
        self.inspect('confirmed-running', anchor)
        interrupted = self.root / 'confirmed-interrupted'
        with patch.object(backup_admin, '_stamp_recovery', side_effect=RuntimeError('simulated interruption')):
            with self.assertRaisesRegex(RuntimeError, 'simulated interruption'):
                restore_backup(self.root / 'confirmed-running', interrupted, anchor['backupId'],
                               anchor['manifestSha256'], self.instance_id, True)
        self.assertTrue((interrupted / RESTORE_SENTINEL).is_file())
        with self.assertRaises(InstanceError):
            verify_expected(self.restored_items(interrupted), self.instance_id)
        target = self.root / 'confirmed-restored'
        restored = restore_backup(self.root / 'confirmed-running', target, anchor['backupId'],
                                  anchor['manifestSha256'], self.instance_id, True)
        self.assertTrue((target / RESTORE_SENTINEL).is_file())
        with self.assertRaises(InstanceError):
            verify_expected(self.restored_items(target), self.instance_id, restored['recoveryId'])
        verify_restored(target, anchor['backupId'], self.instance_id, restored['recoveryId'],
                        restored['restoredManifestSha256'], True)
        recovered = LocalJobs(target / 'jobs.sqlite')
        self.assertEqual(recovered.get(job_a, owner_a)['state'], 'CANCELLED')
        self.assertEqual(recovered.get(job_b, owner_b)['state'], 'CANCELLED')
        self.assertIsNone(recovered.get(job_a, owner_b))
        self.assertIsNone(recovered.get(job_b, owner_a))
        with recovered.connect() as db:
            self.assertIsNone(db.execute('SELECT stopped_at FROM job_executions WHERE job_id=? AND token=?',
                                         (job_b, unconfirmed['token'])).fetchone()['stopped_at'])
        self.assertIsNone(AuthStore(target / 'auth.sqlite').authenticate(session['sessionToken']))

    def test_existing_conflicting_backup_is_refused_before_restoring(self):
        owner_a, owner_b = self.auth.create_account(), self.auth.create_account()
        project = self.projects.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原文'}],
                                       [], 45000, '', owner_id=owner_a)
        self.jobs.create('preview', {'projectId': project['id']}, owner_id=owner_b)
        # Model a backup produced before job ownership checks existed.
        with patch.object(backup_admin, '_validate_job_ownership'):
            old = self.create('old-conflicting')
        with self.assertRaisesRegex(BackupError, '^BACKUP_JOB_OWNERSHIP_MISMATCH$'):
            self.inspect('old-conflicting', old)
        with self.assertRaisesRegex(BackupError, '^BACKUP_JOB_OWNERSHIP_MISMATCH$'):
            restore_backup(self.root / 'old-conflicting', self.root / 'refused-restore', old['backupId'],
                           old['manifestSha256'], self.instance_id, True)
        self.assertFalse((self.root / 'refused-restore').exists())

    def test_restored_verification_keeps_barrier_for_cross_owner_job(self):
        owner_a, owner_b = self.auth.create_account(), self.auth.create_account()
        project = self.projects.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原文'}],
                                       [], 45000, '', owner_id=owner_a)
        job = self.jobs.create('preview', {'projectId': project['id']}, owner_id=owner_a)
        anchor = self.create('before-restore-check')
        target = self.root / 'restore-conflict'
        restored = restore_backup(self.root / 'before-restore-check', target, anchor['backupId'],
                                  anchor['manifestSha256'], self.instance_id, True)
        with closing(sqlite3.connect(target / 'jobs.sqlite')) as db:
            db.execute('UPDATE jobs SET owner_id=? WHERE id=?', (owner_b, job))
            db.commit()
        # Simulate an older restoration receipt whose manifest accurately
        # describes the conflicting database; this isolates relationship checks.
        manifest_path = target / backup_admin.RESTORED_MANIFEST
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        raw_db = (target / 'jobs.sqlite').read_bytes()
        record = next(item for item in manifest['files'] if item['path'] == 'jobs.sqlite')
        record.update(size=len(raw_db), sha256=hashlib.sha256(raw_db).hexdigest())
        raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
        manifest_path.write_bytes(raw)
        with self.assertRaisesRegex(BackupError, '^BACKUP_JOB_OWNERSHIP_MISMATCH$'):
            verify_restored(target, anchor['backupId'], self.instance_id, restored['recoveryId'],
                            hashlib.sha256(raw).hexdigest(), True)
        self.assertTrue((target / RESTORE_SENTINEL).is_file())
        self.restore('before-restore-check', 'restore-good-after-conflict', anchor)

    def test_job_diagnostics_cli_is_paginated_redacted_and_read_only(self):
        owner_a, owner_b = self.auth.create_account(), self.auth.create_account()
        project = self.projects.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '敏感转写标记'}],
                                       [], 45000, '', owner_id=owner_a)
        source = b'shared-diagnostic-source'
        upload = self.uploads.create(len(source), hashlib.sha256(source).hexdigest(), owner_id=owner_a)
        self.uploads.append(upload, 0, source, owner_id=owner_a)
        self.uploads.finish(upload, owner_id=owner_a)
        shared_a = self.projects.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '甲'}],
                                        [], 45000, '', upload_id=upload, owner_id=owner_a)
        shared_b = self.projects.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '乙'}],
                                        [], 45000, '', upload_id=upload, owner_id=owner_a)
        shared_jobs = [self.jobs.create('preview', {'projectId': item['id']}, owner_id=owner_a)
                       for item in (shared_a, shared_b)]
        good = self.jobs.create('preview', {'projectId': project['id']}, owner_id=owner_a)
        mismatch = self.jobs.create('preview', {'projectId': project['id'], 'secret': '绝不输出'}, owner_id=owner_b)
        legacy_mismatch = self.jobs.create('analyze', {'uploadId': upload})
        missing = self.jobs.create('analyze', {'uploadId': 'f' * 32}, owner_id=owner_a)
        invalid = self.jobs.create('preview', {'projectId': '敏感非法编号'}, owner_id=owner_a)
        broken = self.jobs.create('preview', {}, owner_id=owner_a)
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET payload=? WHERE id=?', ('敏感损坏正文', broken))
            db.execute('UPDATE jobs SET result=? WHERE id=?', (json.dumps({'projectId': project['id']}), mismatch))
        def snapshot():
            result = []
            for path in (self.projects.database, self.jobs.database, self.uploads.root / 'uploads.sqlite', self.auth.database):
                with closing(sqlite3.connect(path)) as db:
                    result.append(tuple(db.iterdump()))
            return result
        before = snapshot()
        args = [sys.executable, str(ROOT / 'workers/media/backup_admin.py'), 'diagnose-job-ownership',
                '--projects', str(self.projects.database), '--jobs', str(self.jobs.database),
                '--uploads', str(self.uploads.root), '--artifacts', str(self.artifacts), '--auth', str(self.auth.database),
                '--instance-id', self.instance_id, '--confirm-offline', '--limit', '1']
        def run(*extra):
            proc = subprocess.run([*args, *extra], cwd=ROOT, capture_output=True, timeout=30)
            return proc.returncode, json.loads(proc.stdout.decode('utf-8'))
        items = []
        cursor = None
        while True:
            code, report = run(*(['--after', cursor] if cursor else []))
            self.assertEqual(code, 0, report)
            self.assertEqual(report['status'], 'review')
            items.extend(report['items'])
            cursor = report['nextAfter']
            if cursor is None:
                break
        self.assertEqual([item['jobId'] for item in items], sorted([mismatch, legacy_mismatch, missing, invalid, broken]))
        reasons = {item['jobId']: item['issues'][0]['reason'] for item in items}
        self.assertEqual(reasons, {mismatch: 'OWNER_MISMATCH', legacy_mismatch: 'OWNER_MISMATCH', missing: 'TARGET_MISSING',
                                   invalid: 'REFERENCE_INVALID', broken: 'DOCUMENT_INVALID'})
        mismatch_issues = next(item['issues'] for item in items if item['jobId'] == mismatch)
        self.assertEqual({item['field'] for item in mismatch_issues}, {'payload.projectId', 'result.projectId'})
        self.assertNotIn(good, reasons)
        self.assertTrue(all(job not in reasons for job in shared_jobs))
        rendered = json.dumps(items, ensure_ascii=False)
        for secret in (owner_a, owner_b, '绝不输出', '敏感非法编号', '敏感损坏正文', '敏感转写标记'):
            self.assertNotIn(secret, rendered)
        self.assertEqual(snapshot(), before)
        self.assertEqual(run('--instance-id', 'e' * 32)[1]['error'], 'INSTANCE_CHANGED')
        self.assertEqual(run('--after', 'invalid')[1]['error'], 'DIAGNOSTIC_PAGE_INVALID')
        no_confirmation = subprocess.run([arg for arg in args if arg != '--confirm-offline'], cwd=ROOT,
                                         capture_output=True, timeout=30)
        self.assertEqual(json.loads(no_confirmation.stdout.decode('utf-8'))['error'], 'OFFLINE_CONFIRMATION_REQUIRED')
        with self.assertRaisesRegex(BackupError, 'BACKUP_JOB_OWNERSHIP_MISMATCH'):
            self.create('diagnosed-conflict')
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET owner_id=? WHERE id=?', (owner_a, mismatch))
            db.execute('UPDATE jobs SET owner_id=? WHERE id=?', (owner_a, legacy_mismatch))
        anchor = self.create('diagnostic-repaired')
        self.assertEqual(self.inspect('diagnostic-repaired', anchor)['backupId'], anchor['backupId'])

    def test_job_diagnostics_requires_restored_batch_and_detects_invalid_job_id(self):
        anchor = self.create('diagnostic-source')
        restored = self.restore('diagnostic-source', 'diagnostic-restored', anchor)
        root = self.root / 'diagnostic-restored'
        arguments = (root / 'projects.sqlite', root / 'jobs.sqlite', root / 'uploads', root / 'artifacts',
                     root / 'auth.sqlite', self.instance_id)
        with self.assertRaises(backup_admin.InstanceError):
            backup_admin.diagnose_job_ownership(*arguments, None, True)
        result = backup_admin.diagnose_job_ownership(*arguments, restored['recoveryId'], True)
        self.assertEqual(result['items'], [])
        with self.assertRaises(backup_admin.InstanceError):
            backup_admin.diagnose_job_ownership(*arguments[:4], None, self.instance_id,
                                                restored['recoveryId'], True, confirm_no_auth=True)
        command = [sys.executable, str(ROOT / 'workers/media/backup_admin.py'), 'diagnose-job-ownership',
                   '--projects', str(root / 'projects.sqlite'), '--jobs', str(root / 'jobs.sqlite'),
                   '--uploads', str(root / 'uploads'), '--artifacts', str(root / 'artifacts'),
                   '--auth', str(root / 'auth.sqlite'), '--instance-id', self.instance_id,
                   '--recovery-id', restored['recoveryId'], '--confirm-offline']
        proc = subprocess.run(command, cwd=ROOT, capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout.decode('utf-8'))['items'], [])
        jobs = LocalJobs(root / 'jobs.sqlite')
        job = jobs.create('preview', {})
        with jobs.connect() as db:
            db.execute('UPDATE jobs SET id=? WHERE id=?', ('', job))
        with self.assertRaisesRegex(BackupError, 'DIAGNOSTIC_JOB_ID_INVALID'):
            backup_admin.diagnose_job_ownership(*arguments, restored['recoveryId'], True)

    def test_job_diagnostics_requires_explicit_no_auth_confirmation(self):
        root = self.root / 'no-auth-diagnostics'
        root.mkdir()
        artifacts = root / 'artifacts'
        artifacts.mkdir()
        projects, jobs, uploads = LocalRevisions(root / 'projects.sqlite'), LocalJobs(root / 'jobs.sqlite'), LocalUploads(root / 'uploads')
        instance_id = bind(components(projects.database, jobs.database, uploads.root, artifacts))
        args = (projects.database, jobs.database, uploads.root, artifacts, None, instance_id, None)
        with self.assertRaisesRegex(BackupError, 'BACKUP_AUTH_CONFIGURATION_UNCONFIRMED'):
            backup_admin.diagnose_job_ownership(*args, True)
        self.assertEqual(backup_admin.diagnose_job_ownership(*args, True, confirm_no_auth=True)['items'], [])

    def test_locked_restoration_job_diagnostics_preserves_barrier(self):
        owner_a, owner_b = self.auth.create_account(), self.auth.create_account()
        project = self.projects.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '保密原文'}],
                                       [], 45000, '', owner_id=owner_a)
        jobs = [self.jobs.create('preview', {'projectId': project['id'], 'secret': '不应回显'}, owner_id=owner_b)
                for _ in range(2)]
        # Model an old tool that completed restoration before ownership checking existed.
        with patch.object(backup_admin, '_validate_job_ownership'):
            anchor = self.create('legacy-conflicting-backup')
            target = self.root / 'legacy-conflicting-restore'
            restored = restore_backup(self.root / 'legacy-conflicting-backup', target, anchor['backupId'],
                                      anchor['manifestSha256'], self.instance_id, True)
        sentinel = target / RESTORE_SENTINEL
        before = {path.relative_to(target).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                  for path in target.rglob('*') if path.is_file()}
        command = [sys.executable, str(ROOT / 'workers/media/backup_admin.py'), 'diagnose-restored-job-ownership',
                   str(target), '--backup-id', anchor['backupId'], '--instance-id', self.instance_id,
                   '--recovery-id', restored['recoveryId'], '--restored-manifest-sha256',
                   restored['restoredManifestSha256'], '--confirm-offline', '--limit', '1']
        def run(*extra):
            proc = subprocess.run([*command, *extra], cwd=ROOT, capture_output=True, timeout=30)
            return proc.returncode, json.loads(proc.stdout.decode('utf-8'))
        code, first = run()
        self.assertEqual(code, 0, first)
        self.assertEqual(first['status'], 'review')
        self.assertEqual(first['items'][0]['issues'][0]['reason'], 'OWNER_MISMATCH')
        self.assertIsNotNone(first['nextAfter'])
        code, second = run('--after', first['nextAfter'])
        self.assertEqual(code, 0, second)
        self.assertEqual(sorted([first['items'][0]['jobId'], second['items'][0]['jobId']]), sorted(jobs))
        self.assertIsNone(second['nextAfter'])
        output = json.dumps([first, second], ensure_ascii=False)
        for secret in (owner_a, owner_b, '保密原文', '不应回显', str(target)):
            self.assertNotIn(secret, output)
        self.assertEqual(before, {path.relative_to(target).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                                  for path in target.rglob('*') if path.is_file()})
        with self.assertRaisesRegex(BackupError, 'BACKUP_JOB_OWNERSHIP_MISMATCH'):
            verify_restored(target, anchor['backupId'], self.instance_id, restored['recoveryId'],
                            restored['restoredManifestSha256'], True)
        with self.assertRaises(backup_admin.InstanceError):
            verify_expected(self.restored_items(target), self.instance_id, restored['recoveryId'])
        self.assertTrue(sentinel.is_file())
        for option, value in (('--backup-id', 'a' * 32), ('--recovery-id', 'b' * 32),
                              ('--instance-id', 'c' * 32), ('--restored-manifest-sha256', 'd' * 64)):
            code, result = run(option, value)
            self.assertNotEqual(code, 0, result)
            self.assertTrue(sentinel.is_file())
        no_confirmation = subprocess.run([x for x in command if x != '--confirm-offline'], cwd=ROOT,
                                         capture_output=True, timeout=30)
        self.assertEqual(json.loads(no_confirmation.stdout.decode('utf-8'))['error'], 'OFFLINE_CONFIRMATION_REQUIRED')
        missing_file = target / 'jobs.sqlite'
        missing_file.rename(target / 'jobs.missing')
        self.assertEqual(run()[1]['error'], 'RESTORE_CONTENT_MISMATCH')
        (target / 'jobs.missing').rename(missing_file)
        original_jobs = missing_file.read_bytes()
        missing_file.write_bytes(original_jobs + b'corrupted')
        self.assertEqual(run()[1]['error'], 'RESTORE_CONTENT_MISMATCH')
        missing_file.write_bytes(original_jobs)
        self.assertTrue(sentinel.is_file())
        (target / 'artifacts' / 'unexpected').write_text('modified', encoding='utf-8')
        self.assertEqual(run()[1]['error'], 'RESTORE_CONTENT_MISMATCH')
        (target / 'artifacts' / 'unexpected').unlink()
        sentinel.write_text('incomplete', encoding='ascii')
        self.assertEqual(run()[1]['error'], 'INSTANCE_RESTORE_INCOMPLETE')
        sentinel.unlink()
        self.assertEqual(run()[1]['error'], 'INSTANCE_RESTORE_NOT_LOCKED')
        sentinel.write_text('awaiting-verification', encoding='ascii')
        original = backup_admin._diagnostic_page
        def change_during_read(*args):
            report = original(*args)
            (target / 'artifacts' / 'late').write_text('changed', encoding='utf-8')
            return report
        with patch.object(backup_admin, '_diagnostic_page', side_effect=change_during_read):
            with self.assertRaisesRegex(BackupError, 'RESTORE_CONTENT_MISMATCH'):
                backup_admin.diagnose_restored_job_ownership(target, anchor['backupId'], self.instance_id,
                                                            restored['recoveryId'], restored['restoredManifestSha256'], True)
        self.assertTrue(sentinel.is_file())
        (target / 'artifacts' / 'late').unlink()
        script = '''import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import backup_admin
backup_admin._diagnostic_page = lambda *args: os._exit(71)
backup_admin.diagnose_restored_job_ownership(Path(sys.argv[2]), *sys.argv[3:7], True)
'''
        crashed = subprocess.run([sys.executable, '-c', script, str(ROOT / 'workers/media'), str(target),
                                  anchor['backupId'], self.instance_id, restored['recoveryId'],
                                  restored['restoredManifestSha256']], cwd=ROOT, capture_output=True, timeout=30)
        self.assertEqual(crashed.returncode, 71, crashed.stderr)
        self.assertTrue(sentinel.is_file())
        self.assertEqual(run()[0], 0)
        with self.jobs.connect() as db:
            db.executemany('UPDATE jobs SET owner_id=? WHERE id=?', [(owner_a, job) for job in jobs])
        corrected = self.create('corrected-source')
        self.restore('corrected-source', 'corrected-restore', corrected)
        recovered_jobs = LocalJobs(self.root / 'corrected-restore' / 'jobs.sqlite')
        self.assertIsNotNone(recovered_jobs.get(jobs[0], owner_a))
        self.assertIsNone(recovered_jobs.get(jobs[0], owner_b))

    def test_archived_backup_job_diagnostics_keeps_restore_blocked(self):
        owner_a, owner_b = self.auth.create_account(), self.auth.create_account()
        media = b'shared-media'
        upload = self.uploads.create(len(media), hashlib.sha256(media).hexdigest(), owner_id=owner_a)
        self.uploads.append(upload, 0, media, owner_id=owner_a)
        self.uploads.finish(upload, owner_id=owner_a)
        projects = [self.projects.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '隐私原话'}],
                                         [], 45000, '', upload_id=upload, owner_id=owner_a) for _ in range(2)]
        valid = [self.jobs.create('preview', {'projectId': project['id']}, owner_id=owner_a)
                 for project in projects]
        bad_project = self.jobs.create('preview', {'projectId': projects[0]['id'], 'secret': '私密字段'}, owner_id=owner_b)
        bad_upload = self.jobs.create('analyze', {'uploadId': upload}, owner_id=owner_b)
        with patch.object(backup_admin, '_validate_job_ownership'):
            anchor = self.create('legacy-archive')
        target = self.root / 'legacy-archive'
        def source_snapshot():
            result = []
            for path in (self.projects.database, self.jobs.database, self.uploads.root / 'uploads.sqlite', self.auth.database):
                with closing(sqlite3.connect(path)) as db:
                    result.append(tuple(db.iterdump()))
            return result
        source_before = source_snapshot()
        before = {p.relative_to(target).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in target.rglob('*') if p.is_file()}
        command = [sys.executable, str(ROOT / 'workers/media/backup_admin.py'), 'diagnose-backup-job-ownership',
                   str(target), '--backup-id', anchor['backupId'], '--manifest-sha256', anchor['manifestSha256'],
                   '--instance-id', self.instance_id, '--confirm-offline', '--limit', '1']
        def run(*extra):
            proc = subprocess.run([*command, *extra], cwd=ROOT, capture_output=True, timeout=30)
            return proc.returncode, json.loads(proc.stdout.decode('utf-8'))
        code, first = run()
        self.assertEqual(code, 0, first)
        self.assertEqual(first['status'], 'review')
        self.assertEqual(first['items'][0]['issues'][0]['reason'], 'OWNER_MISMATCH')
        self.assertIsNotNone(first['nextAfter'])
        code, second = run('--after', first['nextAfter'])
        self.assertEqual(code, 0, second)
        self.assertIsNone(second['nextAfter'])
        self.assertEqual(sorted([first['items'][0]['jobId'], second['items'][0]['jobId']]),
                         sorted([bad_project, bad_upload]))
        rendered = json.dumps([first, second], ensure_ascii=False)
        for secret in (owner_a, owner_b, '私密字段', '隐私原话', str(target), *valid):
            self.assertNotIn(secret, rendered)
        self.assertEqual(before, {p.relative_to(target).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                                  for p in target.rglob('*') if p.is_file()})
        with self.assertRaisesRegex(BackupError, 'BACKUP_JOB_OWNERSHIP_MISMATCH'):
            self.inspect('legacy-archive', anchor)
        with self.assertRaisesRegex(BackupError, 'BACKUP_JOB_OWNERSHIP_MISMATCH'):
            restore_backup(target, self.root / 'blocked-archive-restore', anchor['backupId'],
                           anchor['manifestSha256'], self.instance_id, True)
        self.assertFalse((self.root / 'blocked-archive-restore').exists())
        for option, value in (('--backup-id', 'a' * 32), ('--instance-id', 'b' * 32),
                              ('--manifest-sha256', 'c' * 64)):
            self.assertNotEqual(run(option, value)[0], 0)
        no_confirmation = subprocess.run([x for x in command if x != '--confirm-offline'], cwd=ROOT,
                                         capture_output=True, timeout=30)
        self.assertEqual(json.loads(no_confirmation.stdout.decode('utf-8'))['error'], 'OFFLINE_CONFIRMATION_REQUIRED')
        sentinel = target / BACKUP_SENTINEL
        sentinel.write_text('incomplete', encoding='ascii')
        self.assertEqual(run()[1]['error'], 'BACKUP_INCOMPLETE')
        sentinel.unlink()
        file = target / 'data' / 'jobs.sqlite'
        original = file.read_bytes()
        file.rename(target / 'jobs.missing')
        self.assertEqual(run()[1]['error'], 'BACKUP_CONTENT_MISMATCH')
        (target / 'jobs.missing').rename(file)
        file.write_bytes(original + b'corrupt')
        self.assertEqual(run()[1]['error'], 'BACKUP_CONTENT_MISMATCH')
        file.write_bytes(original)
        page = backup_admin._diagnostic_page
        def change_during_read(*args):
            report = page(*args)
            (target / 'data' / 'artifacts' / 'late').write_text('changed', encoding='utf-8')
            return report
        with patch.object(backup_admin, '_diagnostic_page', side_effect=change_during_read):
            with self.assertRaisesRegex(BackupError, 'BACKUP_CONTENT_MISMATCH'):
                backup_admin.diagnose_backup_job_ownership(target, anchor['backupId'], anchor['manifestSha256'],
                                                           self.instance_id, True)
        (target / 'data' / 'artifacts' / 'late').unlink()
        script = '''import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import backup_admin
backup_admin._diagnostic_page = lambda *args: os._exit(71)
backup_admin.diagnose_backup_job_ownership(Path(sys.argv[2]), *sys.argv[3:6], True)
'''
        crashed = subprocess.run([sys.executable, '-c', script, str(ROOT / 'workers/media'), str(target),
                                  anchor['backupId'], anchor['manifestSha256'], self.instance_id],
                                 cwd=ROOT, capture_output=True, timeout=30)
        self.assertEqual(crashed.returncode, 71, crashed.stderr)
        self.assertEqual(run()[0], 0)
        self.assertEqual(before, {p.relative_to(target).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                                  for p in target.rglob('*') if p.is_file()})
        self.assertEqual(source_snapshot(), source_before)
        with self.jobs.connect() as db:
            db.executemany('UPDATE jobs SET owner_id=? WHERE id=?', [(owner_a, bad_project), (owner_a, bad_upload)])
        corrected = self.create('archive-source-corrected')
        self.restore('archive-source-corrected', 'archive-recovered', corrected)
        restored_jobs = LocalJobs(self.root / 'archive-recovered' / 'jobs.sqlite')
        self.assertIsNotNone(restored_jobs.get(bad_project, owner_a))
        self.assertIsNone(restored_jobs.get(bad_project, owner_b))

    def test_archived_diagnostics_supports_restored_source_and_no_auth(self):
        first = self.create('diagnostic-origin')
        recovery = self.restore('diagnostic-origin', 'diagnostic-origin-restored', first)
        source = self.root / 'diagnostic-origin-restored'
        later = create_backup(self.root / 'diagnostic-from-restored', source / 'projects.sqlite', source / 'jobs.sqlite',
                              source / 'uploads', source / 'artifacts', source / 'auth.sqlite', self.instance_id,
                              recovery['recoveryId'], True)
        report = backup_admin.diagnose_backup_job_ownership(self.root / 'diagnostic-from-restored', later['backupId'],
                                                            later['manifestSha256'], self.instance_id, True)
        self.assertEqual(report['items'], [])
        root = self.root / 'diagnostic-archive-no-auth'
        root.mkdir()
        artifacts = root / 'artifacts'
        artifacts.mkdir()
        projects, jobs, uploads = LocalRevisions(root / 'projects.sqlite'), LocalJobs(root / 'jobs.sqlite'), LocalUploads(root / 'uploads')
        instance = bind(components(projects.database, jobs.database, uploads.root, artifacts))
        snapshot = create_backup(self.root / 'diagnostic-no-auth-archive', projects.database, jobs.database,
                                 uploads.root, artifacts, None, instance, None, True, confirm_no_auth=True)
        result = backup_admin.diagnose_backup_job_ownership(self.root / 'diagnostic-no-auth-archive', snapshot['backupId'],
                                                            snapshot['manifestSha256'], instance, True)
        self.assertEqual(result['items'], [])

    def test_two_backups_detect_mixed_files_and_restored_generations(self):
        (self.artifacts / 'context.txt').write_text('version one', encoding='utf-8')
        first = self.create('first')
        self.projects.create([{'id': 's2', 'startMs': 0, 'endMs': 45000, 'text': '新数据'}], [], 45000, '')
        self.jobs.create('preview', {'projectId': self.project['id'], 'source': str(self.source)})
        new_data = b'second-private-source'
        new_upload = self.uploads.create(len(new_data), hashlib.sha256(new_data).hexdigest())
        self.uploads.append(new_upload, 0, new_data)
        self.uploads.finish(new_upload)
        self.auth.create_account()
        (self.artifacts / 'later.txt').write_text('later', encoding='utf-8')
        (self.artifacts / 'context.txt').write_text('version two', encoding='utf-8')
        second = self.create('second')
        self.assertNotEqual(first['backupId'], second['backupId'])
        self.assertEqual(self.inspect('first', first)['instanceId'], self.instance_id)
        self.assertEqual(self.inspect('second', second)['backupId'], second['backupId'])
        for relative in ('projects.sqlite', 'jobs.sqlite', 'uploads/uploads.sqlite', 'auth.sqlite'):
            mixed = self.root / ('mixed-' + relative.replace('/', '-'))
            shutil.copytree(self.root / 'second', mixed)
            shutil.copy2(self.root / 'first' / 'data' / relative, mixed / 'data' / relative)
            self.assertNotEqual((mixed / 'data' / relative).read_bytes(), (self.root / 'second' / 'data' / relative).read_bytes())
            with self.assertRaisesRegex(BackupError, 'BACKUP_CONTENT_MISMATCH'):
                inspect_backup(mixed, second['backupId'], second['manifestSha256'], self.instance_id)
        for role in ('uploads', 'artifacts'):
            mixed = self.root / ('mixed-directory-' + role)
            shutil.copytree(self.root / 'second', mixed)
            (mixed / 'data' / role).rename(self.root / ('saved-' + role))
            shutil.copytree(self.root / 'first' / 'data' / role, mixed / 'data' / role)
            with self.assertRaisesRegex(BackupError, 'BACKUP_CONTENT_MISMATCH'):
                inspect_backup(mixed, second['backupId'], second['manifestSha256'], self.instance_id)
        restored_first = self.restore('first', 'restored-first', first)
        restored_second = self.restore('second', 'restored-second', second)
        a, b = self.root / 'restored-first', self.root / 'restored-second'
        verify_restored(a, first['backupId'], self.instance_id, restored_first['recoveryId'], restored_first['restoredManifestSha256'], True)
        verify_restored(b, second['backupId'], self.instance_id, restored_second['recoveryId'], restored_second['restoredManifestSha256'], True)
        shutil.copy2(self.root / 'first' / 'data' / 'artifacts' / 'context.txt', b / 'artifacts' / 'context.txt')
        with self.assertRaisesRegex(BackupError, 'RESTORE_CONTENT_MISMATCH'):
            verify_restored(b, second['backupId'], self.instance_id, restored_second['recoveryId'], restored_second['restoredManifestSha256'], True)
        (b / 'artifacts' / 'context.txt').write_text('version two', encoding='utf-8')
        verify_restored(b, second['backupId'], self.instance_id, restored_second['recoveryId'], restored_second['restoredManifestSha256'], True)
        verify_expected(self.restored_items(a), self.instance_id, restored_first['recoveryId'])
        verify_expected(self.restored_items(b), self.instance_id, restored_second['recoveryId'])
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RECOVERY_CHANGED'):
            verify_expected(self.restored_items(b), self.instance_id, restored_first['recoveryId'])
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RECOVERY_ID_REQUIRED'):
            verify_expected(self.restored_items(a), self.instance_id, None)
        for role in ('uploads', 'artifacts'):
            (a / role).rename(a / (role + '-saved'))
            shutil.copytree(b / role, a / role)
            with self.assertRaisesRegex(InstanceError, 'INSTANCE_RECOVERY_MISMATCH'):
                verify_expected(self.restored_items(a), self.instance_id, restored_first['recoveryId'])
            (a / role).rename(a / (role + '-other-backup'))
            (a / (role + '-saved')).rename(a / role)
        shutil.copy2(b / 'jobs.sqlite', a / 'jobs.sqlite')
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RECOVERY_MISMATCH'):
            verify_expected(self.restored_items(a), self.instance_id, restored_first['recoveryId'])
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RECOVERY_MISMATCH'):
            create_backup(self.root / 'mixed-source-backup', a / 'projects.sqlite', a / 'jobs.sqlite',
                          a / 'uploads', a / 'artifacts', a / 'auth.sqlite', self.instance_id, restored_first['recoveryId'], True)
        self.assertFalse((self.root / 'mixed-source-backup').exists())

    def test_backup_of_a_restored_instance_creates_a_new_generation(self):
        first = self.create('first')
        first_restore = self.restore('first', 'restored', first)
        restored = self.root / 'restored'
        second = create_backup(self.root / 'second', restored / 'projects.sqlite', restored / 'jobs.sqlite',
                               restored / 'uploads', restored / 'artifacts', restored / 'auth.sqlite',
                               self.instance_id, first_restore['recoveryId'], True)
        manifest = self.inspect('second', second)
        self.assertEqual(manifest['sourceRecoveryId'], first_restore['recoveryId'])
        second_restore = self.restore('second', 'second-restore', second)
        verify_expected(self.restored_items(self.root / 'second-restore'), self.instance_id, second_restore['recoveryId'])
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RECOVERY_CHANGED'):
            verify_expected(self.restored_items(self.root / 'second-restore'), self.instance_id, first_restore['recoveryId'])

    def test_inconsistent_recovery_auth_policy_blocks_even_matching_generation(self):
        backup = self.create('first')
        result = self.restore('first', 'restored', backup)
        root = self.root / 'restored'
        marker = root / 'artifacts' / RECOVERY_MARKER
        data = json.loads(marker.read_text(encoding='utf-8'))
        data['requiresAuth'] = False
        marker.write_text(json.dumps(data, separators=(',', ':')), encoding='utf-8')
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RECOVERY_POLICY_MISMATCH'):
            verify_expected(self.restored_items(root), self.instance_id, result['recoveryId'])
        data.pop('requiresAuth')
        marker.write_text(json.dumps(data, separators=(',', ':')), encoding='utf-8')
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RECOVERY_MARKER_INVALID'):
            verify_expected(self.restored_items(root), self.instance_id, result['recoveryId'])

    def test_legacy_authenticated_recovery_requires_auth_configuration(self):
        owner = self.auth.create_account()
        backup = self.create('first')
        result = self.restore('first', 'legacy-auth', backup)
        root = self.root / 'legacy-auth'
        self.downgrade_recovery_policy(root, True)
        env = {key: value for key, value in os.environ.items() if not key.startswith('CUTFLOW_')}
        env.update({'CUTFLOW_INSTANCE_ID': self.instance_id, 'CUTFLOW_RECOVERY_ID': result['recoveryId'],
                    'CUTFLOW_LOCAL_DB': str(root / 'projects.sqlite'), 'CUTFLOW_JOBS_DB': str(root / 'jobs.sqlite'),
                    'CUTFLOW_UPLOAD_DIR': str(root / 'uploads'), 'CUTFLOW_ARTIFACT_DIR': str(root / 'artifacts'),
                    'CUTFLOW_AUTH_DB': str(root / 'auth.sqlite')})
        api = subprocess.run([sys.executable, '-c', 'import apps.api.main'], cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(api.returncode, 0, api.stderr.decode(errors='replace'))
        env.pop('CUTFLOW_AUTH_DB')
        api = subprocess.run([sys.executable, '-c', 'import apps.api.main'], cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertNotEqual(api.returncode, 0)
        self.assertIn(b'INSTANCE_RECOVERY_AUTH_UNKNOWN', api.stderr)
        cli = [sys.executable, str(ROOT / 'workers/media/backup_admin.py')]
        target = self.root / 'legacy-auth-backup'
        created = subprocess.run([*cli, 'create', str(target), '--projects', str(root / 'projects.sqlite'),
            '--jobs', str(root / 'jobs.sqlite'), '--uploads', str(root / 'uploads'), '--artifacts', str(root / 'artifacts'),
            '--auth', str(root / 'auth.sqlite'), '--instance-id', self.instance_id, '--recovery-id', result['recoveryId'],
            '--confirm-offline'], cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(created.returncode, 0, created.stdout.decode(errors='replace'))
        anchor = json.loads(created.stdout)
        upgraded = self.restore('legacy-auth-backup', 'legacy-auth-upgraded', anchor)
        upgraded_root = self.root / 'legacy-auth-upgraded'
        with closing(sqlite3.connect(upgraded_root / 'auth.sqlite')) as db:
            self.assertIsNotNone(db.execute('SELECT id FROM accounts WHERE id=?', (owner,)).fetchone())
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RECOVERY_AUTH_REQUIRED'):
            verify_expected(components(upgraded_root / 'projects.sqlite', upgraded_root / 'jobs.sqlite',
                upgraded_root / 'uploads', upgraded_root / 'artifacts'), self.instance_id, upgraded['recoveryId'], False)

    def test_pending_legacy_restore_can_be_verified_without_rewriting_its_manifest(self):
        backup = self.create('first')
        target = self.root / 'legacy-pending'
        real_details = backup_admin._verify_details
        def stamp_v1(items, recovery_id, has_auth):
            for role, kind, path in items:
                if kind == 'db':
                    with closing(sqlite3.connect(path)) as db:
                        db.execute('CREATE TABLE cutflow_recovery_identity '
                                   '(singleton INTEGER PRIMARY KEY, recovery_id TEXT NOT NULL, role TEXT NOT NULL, version INTEGER NOT NULL)')
                        db.execute('INSERT INTO cutflow_recovery_identity VALUES (1, ?, ?, 1)', (recovery_id, role))
                        db.commit()
                else:
                    (path / RECOVERY_MARKER).write_text(json.dumps({'recoveryId': recovery_id, 'role': role, 'version': 1},
                                                                   separators=(',', ':')), encoding='utf-8')
        def legacy_writer_check(items, allow_incomplete=False):
            actual, recovery, policy = real_details(items, allow_incomplete)
            return actual, recovery, True if recovery is not None and policy is None else policy
        with patch.object(backup_admin, '_stamp_recovery', side_effect=stamp_v1), \
             patch.object(backup_admin, '_verify_details', side_effect=legacy_writer_check):
            result = restore_backup(self.root / 'first', target, backup['backupId'], backup['manifestSha256'],
                                    self.instance_id, True)
        self.assertTrue((target / RESTORE_SENTINEL).exists())
        verified = verify_restored(target, backup['backupId'], self.instance_id, result['recoveryId'],
                                   result['restoredManifestSha256'], True)
        self.assertEqual(verified['status'], 'verified')
        self.assertFalse((target / RESTORE_SENTINEL).exists())
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RECOVERY_AUTH_UNKNOWN'):
            verify_expected(components(target / 'projects.sqlite', target / 'jobs.sqlite', target / 'uploads',
                                       target / 'artifacts'), self.instance_id, result['recoveryId'], False)

    def test_two_restores_of_same_backup_have_distinct_recovery_generations(self):
        backup = self.create('first')
        first = self.restore('first', 'copy-one', backup)
        second = self.restore('first', 'copy-two', backup)
        self.assertNotEqual(first['recoveryId'], second['recoveryId'])
        shutil.copy2(self.root / 'copy-two' / 'jobs.sqlite', self.root / 'copy-one' / 'jobs.sqlite')
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RECOVERY_MISMATCH'):
            verify_expected(self.restored_items(self.root / 'copy-one'), self.instance_id, first['recoveryId'])

    def test_residual_verification_requires_the_correct_recovery_generation(self):
        project = self.projects.create([{'id': 's2', 'startMs': 0, 'endMs': 45000, 'text': '已清理'}], [], 45000, '')
        self.projects.begin_deletion(project['id'])
        self.projects.scrub_project_data(project['id'])
        backup = self.create('first')
        restored = self.restore('first', 'restored', backup)
        root = self.root / 'restored'
        with patch.dict(os.environ, {'CUTFLOW_RECOVERY_ID': restored['recoveryId']}):
            report = storage_admin.verify_project(root / 'projects.sqlite', project['id'], root / 'jobs.sqlite',
                                                   root / 'uploads' / 'uploads.sqlite', artifacts=root / 'artifacts',
                                                   instance_id=self.instance_id)
        self.assertTrue(report['knownDataCleared'], report)
        with patch.dict(os.environ, {'CUTFLOW_RECOVERY_ID': 'f' * 32}):
            report = storage_admin.verify_project(root / 'projects.sqlite', project['id'], root / 'jobs.sqlite',
                                                   root / 'uploads' / 'uploads.sqlite', artifacts=root / 'artifacts',
                                                   instance_id=self.instance_id)
        self.assertIsNone(report['knownDataCleared'])
        self.assertIn('instance_identity_unverified', report['unverifiedChecks'])

    def test_auth_omission_requires_explicit_confirmation(self):
        with self.assertRaisesRegex(BackupError, 'BACKUP_AUTH_CONFIGURATION_UNCONFIRMED'):
            create_backup(self.root / 'no-auth', self.projects.database, self.jobs.database, self.uploads.root,
                          self.artifacts, None, self.instance_id, None, True)
        self.assertFalse((self.root / 'no-auth').exists())

    def test_offline_confirmation_is_required_for_backup_and_restore_verification(self):
        with self.assertRaisesRegex(BackupError, 'OFFLINE_CONFIRMATION_REQUIRED'):
            create_backup(self.root / 'not-confirmed', self.projects.database, self.jobs.database, self.uploads.root,
                          self.artifacts, self.auth.database, self.instance_id, None, False)
        self.assertFalse((self.root / 'not-confirmed').exists())
        backup = self.create('first')
        target = self.root / 'awaiting'
        result = restore_backup(self.root / 'first', target, backup['backupId'], backup['manifestSha256'], self.instance_id, True)
        with self.assertRaisesRegex(BackupError, 'OFFLINE_CONFIRMATION_REQUIRED'):
            verify_restored(target, backup['backupId'], self.instance_id, result['recoveryId'],
                            result['restoredManifestSha256'], False)
        self.assertTrue((target / RESTORE_SENTINEL).exists())

    def test_owned_data_cannot_be_backed_up_without_auth_database(self):
        owner = self.auth.create_account()
        self.jobs.create('preview', {'projectId': self.project['id']}, owner_id=owner)
        with self.assertRaisesRegex(BackupError, 'BACKUP_ACCOUNT_RELATION_INVALID'):
            create_backup(self.root / 'missing-auth', self.projects.database, self.jobs.database, self.uploads.root,
                          self.artifacts, None, self.instance_id, None, True, True)
        self.assertTrue((self.root / 'missing-auth' / BACKUP_SENTINEL).exists())

    def test_untracked_or_orphan_execution_prevents_a_verified_backup(self):
        job = self.jobs.create('preview', {'projectId': self.project['id']})
        with self.jobs.connect() as db:
            db.execute("UPDATE jobs SET state='RUNNING', token='untracked' WHERE id=?", (job,))
        with self.assertRaisesRegex(BackupError, 'BACKUP_EXECUTION_UNVERIFIABLE'):
            self.create('untracked')
        with self.jobs.connect() as db:
            db.execute("UPDATE jobs SET state='QUEUED', token=NULL WHERE id=?", (job,))
            db.execute("INSERT INTO job_executions (job_id, token) VALUES (?, 'orphan')", ('f' * 32,))
        with self.assertRaisesRegex(BackupError, 'BACKUP_EXECUTION_UNVERIFIABLE'):
            self.create('orphan')

    def test_active_lease_with_stopped_execution_blocks_backup(self):
        job = self.jobs.create('preview', {'projectId': self.project['id']})
        claim = self.jobs.claim(kind='preview')
        with self.jobs.connect() as db:
            db.execute('UPDATE job_executions SET stopped_at=unixepoch() WHERE job_id=? AND token=?',
                       (job, claim['token']))
        with self.assertRaisesRegex(BackupError, 'BACKUP_EXECUTION_UNVERIFIABLE'):
            self.create('contradictory-execution')
        self.assertTrue((self.root / 'contradictory-execution' / BACKUP_SENTINEL).is_file())

    def test_no_auth_restore_requires_a_second_explicit_confirmation(self):
        root = self.root / 'without-auth'
        root.mkdir()
        projects = LocalRevisions(root / 'projects.sqlite')
        jobs = LocalJobs(root / 'jobs.sqlite')
        uploads = LocalUploads(root / 'uploads')
        artifacts = root / 'artifacts'
        artifacts.mkdir()
        identity = bind(components(projects.database, jobs.database, uploads.root, artifacts))
        backup = create_backup(self.root / 'without-auth-backup', projects.database, jobs.database, uploads.root,
                               artifacts, None, identity, None, True, True)
        target = self.root / 'without-auth-restore'
        with self.assertRaisesRegex(BackupError, 'RESTORE_AUTH_CONFIGURATION_UNCONFIRMED'):
            restore_backup(self.root / 'without-auth-backup', target, backup['backupId'], backup['manifestSha256'], identity, True)
        self.assertFalse(target.exists())
        result = restore_backup(self.root / 'without-auth-backup', target, backup['backupId'],
                                backup['manifestSha256'], identity, True, True)
        self.assertFalse(result['hasAuth'])
        self.assertFalse((target / 'auth.sqlite').exists())
        self.assertEqual(verify_restored(target, backup['backupId'], identity,
                                         result['recoveryId'], result['restoredManifestSha256'], True)['status'], 'verified')
        env = {key: value for key, value in os.environ.items() if not key.startswith('CUTFLOW_')}
        env.update({'CUTFLOW_INSTANCE_ID': identity, 'CUTFLOW_RECOVERY_ID': result['recoveryId'],
                    'CUTFLOW_LOCAL_DB': str(target / 'projects.sqlite'), 'CUTFLOW_JOBS_DB': str(target / 'jobs.sqlite'),
                    'CUTFLOW_UPLOAD_DIR': str(target / 'uploads'), 'CUTFLOW_ARTIFACT_DIR': str(target / 'artifacts')})
        api = subprocess.run([sys.executable, '-c', 'import apps.api.main'], cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(api.returncode, 0, api.stderr.decode(errors='replace'))
        # Legacy v1 recovery metadata cannot establish whether authentication was originally required.
        self.downgrade_recovery_policy(target, False)
        api = subprocess.run([sys.executable, '-c', 'import apps.api.main'], cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertNotEqual(api.returncode, 0)
        self.assertIn(b'INSTANCE_RECOVERY_AUTH_UNKNOWN', api.stderr)
        check = subprocess.run([sys.executable, str(ROOT / 'workers/media/instance_admin.py'), 'check',
                                 '--projects', str(target / 'projects.sqlite'), '--jobs', str(target / 'jobs.sqlite'),
                                 '--uploads', str(target / 'uploads'), '--artifacts', str(target / 'artifacts'),
                                 '--expected-id', identity, '--expected-recovery-id', result['recoveryId']],
                                cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(json.loads(check.stdout)['error'], 'INSTANCE_RECOVERY_AUTH_UNKNOWN')
        cli = [sys.executable, str(ROOT / 'workers/media/backup_admin.py')]
        create = [*cli, 'create', str(self.root / 'legacy-no-auth-backup'), '--projects', str(target / 'projects.sqlite'),
                  '--jobs', str(target / 'jobs.sqlite'), '--uploads', str(target / 'uploads'), '--artifacts',
                  str(target / 'artifacts'), '--instance-id', identity, '--recovery-id', result['recoveryId'], '--confirm-offline']
        denied = subprocess.run(create, cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertNotEqual(denied.returncode, 0)
        self.assertEqual(json.loads(denied.stdout)['error'], 'BACKUP_AUTH_CONFIGURATION_UNCONFIRMED')
        self.assertFalse((self.root / 'legacy-no-auth-backup').exists())
        created = subprocess.run([*create, '--confirm-no-auth'], cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(created.returncode, 0, created.stdout.decode(errors='replace'))
        upgraded_backup = json.loads(created.stdout)
        common = ['--backup-id', upgraded_backup['backupId'], '--manifest-sha256', upgraded_backup['manifestSha256'],
                  '--instance-id', identity]
        checked = subprocess.run([*cli, 'verify', str(self.root / 'legacy-no-auth-backup'), *common],
                                 cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(checked.returncode, 0, checked.stdout.decode(errors='replace'))
        restored = subprocess.run([*cli, 'restore', str(self.root / 'legacy-no-auth-backup'),
                                   str(self.root / 'legacy-no-auth-upgraded'), *common, '--confirm', '--confirm-no-auth'],
                                  cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(restored.returncode, 0, restored.stdout.decode(errors='replace'))
        upgraded = json.loads(restored.stdout)
        upgraded_root = self.root / 'legacy-no-auth-upgraded'
        verified = subprocess.run([*cli, 'verify-restored', str(upgraded_root), '--backup-id', upgraded_backup['backupId'],
            '--instance-id', identity, '--recovery-id', upgraded['recoveryId'], '--restored-manifest-sha256',
            upgraded['restoredManifestSha256'], '--confirm-offline'], cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(verified.returncode, 0, verified.stdout.decode(errors='replace'))
        self.assertNotEqual(result['recoveryId'], upgraded['recoveryId'])
        env.update({'CUTFLOW_RECOVERY_ID': upgraded['recoveryId'],
                    'CUTFLOW_LOCAL_DB': str(upgraded_root / 'projects.sqlite'), 'CUTFLOW_JOBS_DB': str(upgraded_root / 'jobs.sqlite'),
                    'CUTFLOW_UPLOAD_DIR': str(upgraded_root / 'uploads'), 'CUTFLOW_ARTIFACT_DIR': str(upgraded_root / 'artifacts')})
        api = subprocess.run([sys.executable, '-c', 'import apps.api.main'], cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(api.returncode, 0, api.stderr.decode(errors='replace'))

    def test_missing_active_source_or_cross_account_reference_blocks_backup(self):
        missing = self.source.with_suffix('.held')
        self.source.rename(missing)
        try:
            with self.assertRaisesRegex(BackupError, 'BACKUP_RELATION_INVALID'):
                self.create('missing-source')
            self.assertTrue((self.root / 'missing-source' / BACKUP_SENTINEL).exists())
        finally:
            missing.rename(self.source)
        owner_a, owner_b = self.auth.create_account(), self.auth.create_account()
        data = b'owned-media'
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=owner_a)
        self.uploads.append(upload, 0, data, owner_id=owner_a)
        owned_source = self.uploads.finish(upload, owner_id=owner_a)
        self.projects.create([{'id': 's3', 'startMs': 0, 'endMs': 45000, 'text': '私密'}], [], 45000, '',
                             upload_id=upload, owner_id=owner_b)
        with self.assertRaisesRegex(BackupError, 'BACKUP_RELATION_INVALID'):
            self.create('wrong-owner')
        self.assertTrue(owned_source.exists())

    def test_corrupt_active_source_digest_blocks_backup(self):
        self.source.write_bytes(b'x' * self.source.stat().st_size)
        with self.assertRaisesRegex(BackupError, 'BACKUP_RELATION_INVALID'):
            self.create('corrupt-source')
        self.assertTrue((self.root / 'corrupt-source' / BACKUP_SENTINEL).exists())

    def test_unattached_completed_upload_must_match_its_record(self):
        owner = self.auth.create_account()
        data = b'unattached-completed-source'
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=owner)
        self.uploads.append(upload, 0, data, owner_id=owner)
        path = self.uploads.finish(upload, owner_id=owner)
        for index, altered in enumerate((None, data[:-1], b'x' * len(data))):
            with self.subTest(altered=index):
                if altered is None:
                    path.unlink()
                else:
                    path.write_bytes(altered)
                target = 'invalid-unattached-' + str(index)
                with self.assertRaisesRegex(BackupError, 'BACKUP_UPLOAD_INVALID'):
                    self.create(target)
                self.assertTrue((self.root / target / BACKUP_SENTINEL).exists())
                path.write_bytes(data)
        backup = self.create('valid-unattached')
        self.assertEqual(self.inspect('valid-unattached', backup)['backupId'], backup['backupId'])

    def test_unexpired_upload_requires_its_committed_prefix(self):
        data = b'0123456789'
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest())
        self.uploads.append(upload, 0, data[:4])
        path = self.uploads.root / (upload + '.bin')
        for index, altered in enumerate((None, data[:3], data + b'extra')):
            with self.subTest(altered=index):
                if altered is None:
                    path.unlink()
                else:
                    path.write_bytes(altered)
                target = 'invalid-open-' + str(index)
                with self.assertRaisesRegex(BackupError, 'BACKUP_UPLOAD_INVALID'):
                    self.create(target)
                self.assertTrue((self.root / target / BACKUP_SENTINEL).exists())
                path.write_bytes(data[:4])

    def test_tracked_partial_prefix_corruption_and_missing_segments_block_backup(self):
        owner_a, owner_b = self.auth.create_account(), self.auth.create_account()
        data = bytes(range(256)) * 400
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=owner_a)
        self.uploads.append(upload, 0, data[:70000], owner_id=owner_a)
        self.uploads.append(upload, 70000, data[70000:80000], owner_id=owner_a)
        self.uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=owner_b)
        path = self.uploads.root / (upload + '.bin')
        original = path.read_bytes()
        altered = bytearray(original)
        altered[100] ^= 1
        path.write_bytes(altered)
        with self.assertRaisesRegex(BackupError, 'BACKUP_UPLOAD_INVALID'):
            self.create('prefix-corrupt')
        self.assertTrue((self.root / 'prefix-corrupt' / BACKUP_SENTINEL).exists())
        path.write_bytes(original)
        with self.uploads.connect() as db:
            segments = [tuple(row) for row in db.execute('SELECT upload_id, start_offset, end_offset, sha256 '
                                                        'FROM upload_integrity_segments WHERE upload_id=? ORDER BY start_offset',
                                                        (upload,))]
            self.assertEqual(len(segments), 2)
            db.execute('DELETE FROM upload_integrity_segments WHERE upload_id=? AND start_offset=?', (upload, segments[0][1]))
        with self.assertRaisesRegex(BackupError, 'BACKUP_UPLOAD_INVALID'):
            self.create('prefix-missing-segment')
        with self.uploads.connect() as db:
            db.execute('INSERT INTO upload_integrity_segments VALUES (?,?,?,?)', segments[0])
            db.execute('UPDATE upload_integrity_segments SET sha256=? WHERE upload_id=? AND start_offset=?',
                       ('f' * 64, upload, segments[1][1]))
        with self.assertRaisesRegex(BackupError, 'BACKUP_UPLOAD_INVALID'):
            self.create('prefix-wrong-evidence')
        with self.uploads.connect() as db:
            db.execute('UPDATE upload_integrity_segments SET sha256=? WHERE upload_id=? AND start_offset=?',
                       (segments[1][3], upload, segments[1][1]))
            db.execute('UPDATE upload_integrity_segments SET start_offset=1 WHERE upload_id=? AND start_offset=0', (upload,))
        with self.assertRaisesRegex(BackupError, 'BACKUP_UPLOAD_INVALID'):
            self.create('prefix-discontinuous')
        with self.uploads.connect() as db:
            db.execute('UPDATE upload_integrity_segments SET start_offset=0 WHERE upload_id=? AND start_offset=1', (upload,))
        anchor = self.create('prefix-good')
        self.assertEqual(anchor['unverifiedPrefixUploads'], 0)
        target = self.root / 'prefix-restored'
        restored = restore_backup(self.root / 'prefix-good', target, anchor['backupId'], anchor['manifestSha256'],
                                  self.instance_id, True)
        verified = verify_restored(target, anchor['backupId'], self.instance_id, restored['recoveryId'],
                                   restored['restoredManifestSha256'], True)
        self.assertEqual(verified['unverifiedPrefixBytes'], 0)
        recovered = LocalUploads(target / 'uploads')
        with self.assertRaisesRegex(UploadError, 'NOT_FOUND'):
            recovered.status(upload, owner_b)
        self.assertEqual(recovered.append(upload, 80000, data[80000:], owner_id=owner_a), len(data))
        self.assertEqual(recovered.finish(upload, owner_id=owner_a).read_bytes(), data)

    def test_legacy_partial_prefix_remains_unverified_across_backup_and_migration(self):
        owner_a, owner_b = self.auth.create_account(), self.auth.create_account()
        data = b'old-prefix-and-new-bytes'
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=owner_a)
        self.uploads.append(upload, 0, data[:4], owner_id=owner_a)
        with self.uploads.connect() as db:
            db.execute('DROP TABLE upload_integrity_segments')
            db.execute('DROP TABLE upload_integrity')
        old = self.create('legacy-prefix-backup')
        self.assertEqual((old['unverifiedPrefixUploads'], old['unverifiedPrefixBytes']), (1, 4))
        old_stats = {}
        inspect_backup(self.root / 'legacy-prefix-backup', old['backupId'], old['manifestSha256'], self.instance_id, old_stats)
        self.assertEqual(old_stats['unverifiedPrefixBytes'], 4)
        proc = subprocess.run([sys.executable, str(ROOT / 'workers/media/backup_admin.py'), 'verify',
                               str(self.root / 'legacy-prefix-backup'), '--backup-id', old['backupId'],
                               '--manifest-sha256', old['manifestSha256'], '--instance-id', self.instance_id],
                              cwd=ROOT, capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout.decode('utf-8'))['unverifiedPrefixBytes'], 4)
        self.uploads = LocalUploads(self.live / 'uploads')
        self.uploads.append(upload, 4, data[4:8], owner_id=owner_a)
        migrated = self.create('migrated-prefix-backup')
        self.assertEqual((migrated['unverifiedPrefixUploads'], migrated['unverifiedPrefixBytes']), (1, 4))
        target = self.root / 'migrated-prefix-restore'
        result = restore_backup(self.root / 'migrated-prefix-backup', target, migrated['backupId'],
                                migrated['manifestSha256'], self.instance_id, True)
        self.assertEqual(result['unverifiedPrefixBytes'], 4)
        checked = verify_restored(target, migrated['backupId'], self.instance_id, result['recoveryId'],
                                  result['restoredManifestSha256'], True)
        self.assertEqual(checked['unverifiedPrefixBytes'], 4)
        recovered = LocalUploads(target / 'uploads')
        with self.assertRaisesRegex(UploadError, 'NOT_FOUND'):
            recovered.append(upload, 8, data[8:], owner_id=owner_b)
        recovered.append(upload, 8, data[8:], owner_id=owner_a)
        file = recovered.root / (upload + '.bin')
        file.write_bytes(b'X' + data[1:])
        with self.assertRaisesRegex(UploadError, 'DIGEST_MISMATCH'):
            recovered.finish(upload, owner_id=owner_a)
        file.write_bytes(data)
        self.assertEqual(recovered.finish(upload, owner_id=owner_a).read_bytes(), data)

    def test_upload_integrity_diagnostic_cli_locates_faults_without_mutation(self):
        owner_a, owner_b = self.auth.create_account(), self.auth.create_account()
        data = b'private-upload-for-diagnostics'
        digest = hashlib.sha256(data).hexdigest()
        def partial(owner):
            upload = self.uploads.create(len(data), digest, owner_id=owner)
            self.uploads.append(upload, 0, data[:5], owner_id=owner)
            return upload
        missing, truncated, corrupt, legacy, suffix, healthy, expired, discarded, retiring, oversized, directory, metadata = [
            partial(owner_a if i % 2 == 0 else owner_b) for i in range(12)]
        self.uploads._path(missing).unlink()
        self.uploads._path(truncated).write_bytes(data[:3])
        self.uploads._path(corrupt).write_bytes(b'X' + data[1:5])
        self.uploads._path(oversized).write_bytes(data + b'extra')
        self.uploads._path(directory).unlink()
        self.uploads._path(directory).mkdir()
        with self.uploads._path(suffix).open('ab') as out:
            out.write(data[5:7])
        with self.uploads.connect() as db:
            db.execute('DELETE FROM upload_integrity_segments WHERE upload_id=?', (legacy,))
            db.execute('UPDATE upload_integrity SET legacy_prefix=5 WHERE upload_id=?', (legacy,))
            db.execute('UPDATE uploads SET expires_at=0 WHERE id=?', (expired,))
            db.execute("UPDATE uploads SET state='DISCARDING' WHERE id=?", (discarded,))
            db.execute('UPDATE uploads SET offset=size+1 WHERE id=?', (metadata,))
        with self.projects.connect() as db:
            db.execute('INSERT INTO retiring_uploads (upload_id, retired_at) VALUES (?,unixepoch())', (retiring,))
        self.uploads._path(expired).unlink()
        self.uploads._path(discarded).unlink()
        self.uploads._path(retiring).unlink()
        completed = self.uploads.create(len(data), digest, owner_id=owner_b)
        self.uploads.append(completed, 0, data, owner_id=owner_b)
        self.uploads.finish(completed, owner_id=owner_b).write_bytes(b'X' + data[1:])
        def snapshot():
            values = []
            for path in (self.projects.database, self.jobs.database, self.uploads.db, self.auth.database):
                with closing(sqlite3.connect(path)) as db:
                    values.append(tuple(db.iterdump()))
            values.append({path.name: path.read_bytes() if path.is_file() else '<directory>'
                           for path in self.uploads.root.glob('*.bin')})
            return values
        before = snapshot()
        command = [sys.executable, str(ROOT / 'workers/media/backup_admin.py'), 'diagnose-upload-integrity',
                   '--projects', str(self.projects.database), '--jobs', str(self.jobs.database),
                   '--uploads', str(self.uploads.root), '--artifacts', str(self.artifacts), '--auth', str(self.auth.database),
                   '--instance-id', self.instance_id, '--confirm-offline', '--limit', '2']
        def run(*extra):
            proc = subprocess.run([*command, *extra], cwd=ROOT, capture_output=True, timeout=30)
            return proc.returncode, json.loads(proc.stdout.decode('utf-8'))
        records, cursor = [], None
        while True:
            code, report = run(*(['--after', cursor] if cursor else []))
            self.assertEqual(code, 0, report)
            self.assertEqual(report['integritySchema'], 'current')
            records.extend(report['items'])
            cursor = report['nextAfter']
            if cursor is None:
                break
        self.assertEqual([item['uploadId'] for item in records],
                         sorted([missing, truncated, corrupt, legacy, suffix, completed, oversized, directory, metadata]))
        reasons = {item['uploadId']: item['issues'] for item in records}
        self.assertEqual(reasons[missing], ['FILE_MISSING'])
        self.assertEqual(reasons[truncated], ['FILE_TRUNCATED'])
        self.assertEqual(reasons[corrupt], ['PREFIX_EVIDENCE_INVALID'])
        self.assertEqual(reasons[legacy], ['LEGACY_PREFIX_UNVERIFIED'])
        self.assertEqual(reasons[suffix], ['UNCOMMITTED_SUFFIX'])
        self.assertEqual(reasons[completed], ['FULL_DIGEST_MISMATCH'])
        self.assertEqual(reasons[oversized], ['FILE_OVERSIZED'])
        self.assertEqual(reasons[directory], ['FILE_INVALID'])
        self.assertEqual(reasons[metadata], ['METADATA_INVALID'])
        for skipped in (healthy, expired, discarded, retiring):
            self.assertNotIn(skipped, reasons)
        output = json.dumps(records, ensure_ascii=False)
        for secret in (owner_a, owner_b, digest, data.decode(), str(self.live)):
            self.assertNotIn(secret, output)
        self.assertEqual(snapshot(), before)
        self.assertEqual(run('--instance-id', 'e' * 32)[1]['error'], 'INSTANCE_CHANGED')
        self.assertEqual(run('--after', 'invalid')[1]['error'], 'DIAGNOSTIC_PAGE_INVALID')
        without_confirm = subprocess.run([x for x in command if x != '--confirm-offline'], cwd=ROOT,
                                         capture_output=True, timeout=30)
        self.assertEqual(json.loads(without_confirm.stdout.decode('utf-8'))['error'], 'OFFLINE_CONFIRMATION_REQUIRED')
        for upload in (missing, truncated, corrupt):
            self.uploads._path(upload).write_bytes(data[:5])
        self.uploads._path(oversized).write_bytes(data[:5])
        self.uploads._path(directory).rmdir()
        self.uploads._path(directory).write_bytes(data[:5])
        with self.uploads.connect() as db:
            db.execute('UPDATE uploads SET offset=5 WHERE id=?', (metadata,))
        self.uploads._path(completed).write_bytes(data)
        anchor = self.create('upload-diagnostic-repaired')
        self.assertEqual(anchor['unverifiedPrefixBytes'], 5)
        target = self.root / 'upload-diagnostic-restored'
        result = self.restore('upload-diagnostic-repaired', 'upload-diagnostic-restored', anchor)
        self.assertEqual(result['unverifiedPrefixBytes'], 5)
        restored = LocalUploads(target / 'uploads')
        with self.assertRaisesRegex(UploadError, 'NOT_FOUND'):
            restored.status(missing, owner_b)
        restored.append(missing, 5, data[5:], owner_id=owner_a)
        self.assertEqual(restored.finish(missing, owner_id=owner_a).read_bytes(), data)

    def test_upload_diagnostic_reports_legacy_and_incomplete_schema(self):
        data = b'legacy-partial'
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest())
        self.uploads.append(upload, 0, data[:4])
        with self.uploads.connect() as db:
            db.execute('DROP TABLE upload_integrity_segments')
            db.execute('DROP TABLE upload_integrity')
        args = (self.projects.database, self.jobs.database, self.uploads.root, self.artifacts,
                self.auth.database, self.instance_id, None, True)
        result = backup_admin.diagnose_upload_integrity(*args)
        self.assertEqual(result['integritySchema'], 'legacy')
        self.assertEqual(result['items'][0]['issues'], ['LEGACY_PREFIX_UNVERIFIED'])
        with self.uploads.connect() as db:
            db.execute('CREATE TABLE upload_integrity (upload_id TEXT PRIMARY KEY, legacy_prefix INTEGER)')
        result = backup_admin.diagnose_upload_integrity(*args)
        self.assertEqual(result['integritySchema'], 'incomplete')
        self.assertEqual(result['items'][0]['issues'], ['EVIDENCE_SCHEMA_INCOMPLETE'])
        with self.uploads.connect() as db:
            db.execute('CREATE TABLE upload_integrity_segments (upload_id TEXT PRIMARY KEY)')
        result = backup_admin.diagnose_upload_integrity(*args)
        self.assertEqual(result['integritySchema'], 'invalid')
        self.assertEqual(result['items'][0]['issues'], ['EVIDENCE_SCHEMA_INVALID'])

    def test_upload_diagnostic_respects_recovery_identity_and_no_auth_confirmation(self):
        anchor = self.create('upload-diagnostic-source')
        result = self.restore('upload-diagnostic-source', 'upload-diagnostic-batch', anchor)
        root = self.root / 'upload-diagnostic-batch'
        args = (root / 'projects.sqlite', root / 'jobs.sqlite', root / 'uploads', root / 'artifacts',
                root / 'auth.sqlite', self.instance_id)
        with self.assertRaises(InstanceError):
            backup_admin.diagnose_upload_integrity(*args, None, True)
        with self.assertRaises(InstanceError):
            backup_admin.diagnose_upload_integrity(*args, 'f' * 32, True)
        report = backup_admin.diagnose_upload_integrity(*args, result['recoveryId'], True)
        self.assertEqual(report['items'], [])
        with self.assertRaises(InstanceError):
            backup_admin.diagnose_upload_integrity(*args[:4], None, self.instance_id,
                                                   result['recoveryId'], True, confirm_no_auth=True)
        legacy = self.root / 'upload-diagnostic-no-auth'
        legacy.mkdir()
        artifacts = legacy / 'artifacts'
        artifacts.mkdir()
        projects = LocalRevisions(legacy / 'projects.sqlite')
        jobs = LocalJobs(legacy / 'jobs.sqlite')
        uploads = LocalUploads(legacy / 'uploads')
        instance = bind(components(projects.database, jobs.database, uploads.root, artifacts))
        no_auth = (projects.database, jobs.database, uploads.root, artifacts, None, instance, None, True)
        with self.assertRaisesRegex(BackupError, 'BACKUP_AUTH_CONFIGURATION_UNCONFIRMED'):
            backup_admin.diagnose_upload_integrity(*no_auth)
        self.assertEqual(backup_admin.diagnose_upload_integrity(*no_auth, confirm_no_auth=True)['items'], [])

    def test_global_execution_diagnostics_requires_restored_batch_identity(self):
        anchor = self.create('global-execution-backup')
        recovered = self.restore('global-execution-backup', 'global-execution-restored', anchor)
        root = self.root / 'global-execution-restored'
        command = [sys.executable, str(ROOT / 'workers/media/execution_admin.py'), str(root / 'jobs.sqlite'),
                   '--instance-id', self.instance_id, 'diagnose-global', str(root / 'projects.sqlite'),
                   '--kind', 'orphan', '--confirm-offline']
        clean_env = {key: value for key, value in os.environ.items() if not key.startswith('CUTFLOW_')}
        def run(recovery_id=None):
            env = dict(clean_env)
            if recovery_id is not None:
                env['CUTFLOW_RECOVERY_ID'] = recovery_id
            proc = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, timeout=30)
            return proc.returncode, json.loads(proc.stdout.decode('utf-8'))
        self.assertEqual(run()[1]['error'], 'INSTANCE_RECOVERY_ID_REQUIRED')
        self.assertEqual(run('f' * 32)[1]['error'], 'INSTANCE_RECOVERY_CHANGED')
        code, report = run(recovered['recoveryId'])
        self.assertEqual(code, 0, report)
        self.assertEqual(report['items'], [])

    def test_upload_diagnostic_rejects_invalid_identifier_without_echo(self):
        with closing(sqlite3.connect(self.uploads.db)) as db:
            db.execute("INSERT INTO uploads (id,size,digest,offset,state,expires_at) VALUES (?,1,?,0,'OPEN',unixepoch()+1000)",
                       ('sensitive-invalid-id', 'a' * 64))
            db.commit()
        with self.assertRaisesRegex(BackupError, '^DIAGNOSTIC_UPLOAD_ID_INVALID$'):
            backup_admin.diagnose_upload_integrity(self.projects.database, self.jobs.database, self.uploads.root,
                                                   self.artifacts, self.auth.database, self.instance_id, None, True)

    def test_preexisting_backup_with_broken_unattached_upload_cannot_be_restored(self):
        data = b'unattached-old-backup'
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest())
        self.uploads.append(upload, 0, data)
        path = self.uploads.finish(upload)
        path.unlink()
        # Simulate an archive created by an older tool that lacked this check.
        with patch.object(backup_admin, '_validate_relationships', return_value=0):
            backup = self.create('old-invalid-backup')
        with self.assertRaisesRegex(BackupError, 'BACKUP_UPLOAD_INVALID'):
            self.inspect('old-invalid-backup', backup)
        with self.assertRaisesRegex(BackupError, 'BACKUP_UPLOAD_INVALID'):
            restore_backup(self.root / 'old-invalid-backup', self.root / 'old-invalid-restore',
                           backup['backupId'], backup['manifestSha256'], self.instance_id, True)
        self.assertFalse((self.root / 'old-invalid-restore').exists())

    def test_fully_uploaded_but_unfinished_file_has_its_digest_verified(self):
        data = b'complete-but-not-finished'
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest())
        self.uploads.append(upload, 0, data)
        path = self.uploads.root / (upload + '.bin')
        path.write_bytes(b'x' * len(data))
        with self.assertRaisesRegex(BackupError, 'BACKUP_UPLOAD_INVALID'):
            self.create('bad-unfinished')
        path.write_bytes(data)
        backup = self.create('good-unfinished')
        self.restore('good-unfinished', 'unfinished-restored', backup)
        restored = LocalUploads(self.root / 'unfinished-restored' / 'uploads')
        self.assertEqual(restored.finish(upload).read_bytes(), data)

    def test_uncommitted_upload_suffix_survives_backup_and_can_be_safely_retried(self):
        owner_a, owner_b = self.auth.create_account(), self.auth.create_account()
        data = b'partial-source-data'
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=owner_a)
        self.uploads.append(upload, 0, data[:4], owner_id=owner_a)
        empty = self.uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=owner_b)
        other_data = b'other-completed-upload'
        other = self.uploads.create(len(other_data), hashlib.sha256(other_data).hexdigest(), owner_id=owner_b)
        self.uploads.append(other, 0, other_data, owner_id=owner_b)
        self.uploads.finish(other, owner_id=owner_b)
        script = '''
import os, sys
from pathlib import Path
from local_uploads import LocalUploads
real_fsync = os.fsync
def crash(fd):
    real_fsync(fd)
    os._exit(73)
os.fsync = crash
LocalUploads(Path(sys.argv[1])).append(sys.argv[2], 4, b'partial-', owner_id=sys.argv[3])
'''
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'apps/api')}
        proc = subprocess.run([sys.executable, '-c', script, str(self.uploads.root), upload, owner_a],
                              cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 73)
        self.assertEqual(self.uploads.status(upload, owner_a)['offset'], 4)
        self.assertGreater((self.uploads.root / (upload + '.bin')).stat().st_size, 4)
        backup = self.create('partial-upload')
        self.inspect('partial-upload', backup)
        self.restore('partial-upload', 'partial-restored', backup)
        restored = LocalUploads(self.root / 'partial-restored' / 'uploads')
        self.assertEqual(restored.status(empty, owner_b)['offset'], 0)
        self.assertEqual(restored.status(upload, owner_a)['offset'], 4)
        with self.assertRaisesRegex(UploadError, 'NOT_FOUND'):
            restored.status(upload, owner_b)
        self.assertEqual(restored.completed_path(other, owner_b).read_bytes(), other_data)
        with self.assertRaisesRegex(UploadError, 'NOT_FOUND'):
            restored.completed_path(other, owner_a)
        restored.append(upload, 4, data[4:], owner_id=owner_a)
        self.assertEqual(restored.finish(upload, owner_id=owner_a).read_bytes(), data)

    def test_crash_after_offset_and_segment_updates_rolls_back_both(self):
        owner = self.auth.create_account()
        data = b'atomic-prefix-transaction'
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=owner)
        self.uploads.append(upload, 0, data[:4], owner_id=owner)
        script = '''import os, sqlite3, sys
from pathlib import Path
from local_uploads import LocalUploads
store = LocalUploads(Path(sys.argv[1]))
connect = sqlite3.connect
class CrashConnection(sqlite3.Connection):
    def execute(self, sql, *args):
        result = super().execute(sql, *args)
        if sql.startswith('UPDATE uploads SET offset='):
            os._exit(74)
        return result
sqlite3.connect = lambda *a, **kw: connect(*a, factory=CrashConnection, **kw)
store.append(sys.argv[2], 4, b'ic-pr', owner_id=sys.argv[3])
'''
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'apps/api')}
        proc = subprocess.run([sys.executable, '-c', script, str(self.uploads.root), upload, owner],
                              cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 74, proc.stderr)
        self.assertEqual(self.uploads.status(upload, owner)['offset'], 4)
        with self.uploads.connect() as db:
            segments = db.execute('SELECT start_offset, end_offset, sha256 FROM upload_integrity_segments '
                                  'WHERE upload_id=?', (upload,)).fetchall()
        self.assertEqual([(s['start_offset'], s['end_offset'], s['sha256']) for s in segments],
                         [(0, 4, hashlib.sha256(data[:4]).hexdigest())])
        self.assertGreater(self.uploads._path(upload).stat().st_size, 4)
        anchor = self.create('after-integrity-crash')
        self.assertEqual(anchor['unverifiedPrefixBytes'], 0)
        self.restore('after-integrity-crash', 'integrity-crash-restored', anchor)
        restored = LocalUploads(self.root / 'integrity-crash-restored' / 'uploads')
        restored.append(upload, 4, data[4:], owner_id=owner)
        self.assertEqual(restored.finish(upload, owner_id=owner).read_bytes(), data)

    def test_expired_and_retiring_uploads_can_have_partial_cleanup(self):
        data = b'expired-upload'
        expired = self.uploads.create(len(data), hashlib.sha256(data).hexdigest())
        self.uploads.append(expired, 0, data[:4])
        with self.uploads.connect() as db:
            db.execute('UPDATE uploads SET expires_at=0 WHERE id=?', (expired,))
        (self.uploads.root / (expired + '.bin')).unlink()
        self.projects.begin_deletion(self.project['id'])
        self.source.unlink()
        backup = self.create('partial-cleanup')
        self.inspect('partial-cleanup', backup)
        self.restore('partial-cleanup', 'partial-cleanup-restored', backup)
        self.assertFalse((self.root / 'partial-cleanup-restored' / 'uploads' / (self.upload + '.bin')).exists())

    def test_interrupted_discard_survives_backup_and_worker_resumes_cleanup(self):
        owner_a, owner_b = self.auth.create_account(), self.auth.create_account()
        data = b'private-partial-upload'
        digest = hashlib.sha256(data).hexdigest()
        other = self.uploads.create(len(data), digest, owner_id=owner_b)
        self.uploads.append(other, 0, data, owner_id=owner_b)
        self.uploads.finish(other, owner_id=owner_b)
        script = '''
import os, sys
from pathlib import Path
from local_uploads import LocalUploads
original = Path.unlink
def crash(path, *args, **kwargs):
    if path.name == sys.argv[2] + '.bin':
        if sys.argv[4] == 'after': original(path, *args, **kwargs)
        os._exit(73)
    return original(path, *args, **kwargs)
Path.unlink = crash
LocalUploads(Path(sys.argv[1])).discard(sys.argv[2], sys.argv[3])
'''
        for when in ('before', 'after'):
            with self.subTest(interruption=when):
                upload = self.uploads.create(len(data), digest, 'discard-' + when, owner_a)
                self.uploads.append(upload, 0, data[:5], owner_id=owner_a)
                path = self.uploads.root / (upload + '.bin')
                env = {**os.environ, 'PYTHONPATH': str(ROOT / 'apps/api')}
                proc = subprocess.run([sys.executable, '-c', script, str(self.uploads.root), upload, owner_a, when],
                                      cwd=ROOT, env=env, capture_output=True, timeout=20)
                self.assertEqual(proc.returncode, 73)
                self.assertEqual(path.exists(), when == 'before')
                with self.assertRaisesRegex(UploadError, 'UPLOAD_DISCARDED'):
                    self.uploads.status(upload, owner_a)
                with self.assertRaisesRegex(UploadError, 'NOT_FOUND'):
                    self.uploads.status(upload, owner_b)
                with self.assertRaisesRegex(UploadError, 'UPLOAD_CLOSED'):
                    self.uploads.finish(upload, owner_id=owner_a)
                backup = self.create('discard-backup-' + when)
                self.inspect('discard-backup-' + when, backup)
                result = self.restore('discard-backup-' + when, 'discard-restore-' + when, backup)
                root = self.root / ('discard-restore-' + when)
                worker = subprocess.run([sys.executable, str(ROOT / 'workers/media/local_worker.py'), str(root / 'jobs.sqlite'),
                    '--projects', str(root / 'projects.sqlite'), '--uploads', str(root / 'uploads'),
                    '--artifacts', str(root / 'artifacts'), '--instance-id', self.instance_id,
                    '--recovery-id', result['recoveryId']], cwd=ROOT, capture_output=True, timeout=30)
                self.assertEqual(worker.returncode, 0, worker.stderr.decode(errors='replace'))
                restored = LocalUploads(root / 'uploads')
                with self.assertRaisesRegex(UploadError, 'NOT_FOUND'):
                    restored.status(upload, owner_a)
                self.assertFalse((root / 'uploads' / (upload + '.bin')).exists())
                self.assertEqual(restored.completed_path(other, owner_b).read_bytes(), data)
                self.assertTrue(self.uploads.discard(upload, owner_a))

    def test_discard_interrupted_before_intent_commit_preserves_resumable_upload(self):
        data = b'keep-before-commit'
        upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest())
        self.uploads.append(upload, 0, data[:5])
        script = '''
import os, sys
from pathlib import Path
from contextlib import contextmanager
from local_uploads import LocalUploads
store = LocalUploads(Path(sys.argv[1]))
original = store.connect
@contextmanager
def crash():
    with original() as db:
        yield db
        os._exit(73)
store.connect = crash
store.discard(sys.argv[2])
'''
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'apps/api')}
        proc = subprocess.run([sys.executable, '-c', script, str(self.uploads.root), upload],
                              cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 73)
        self.assertEqual(self.uploads.status(upload)['offset'], 5)
        self.uploads.append(upload, 5, data[5:])
        self.assertEqual(self.uploads.finish(upload).read_bytes(), data)

    def test_restore_cancels_old_path_jobs_and_revokes_old_credentials(self):
        account = self.auth.create_account()
        session = self.auth.redeem_invitation(self.auth.issue_invitation(account))
        outstanding = self.auth.issue_invitation(account)
        running = self.jobs.create('preview', {'projectId': self.project['id'], 'source': str(self.source)})
        claim = self.jobs.claim(kind='preview')
        queued = self.jobs.create('analyze', {'uploadId': self.upload, 'source': str(self.source), 'model': 'model'})
        first = self.create('first')
        self.assertEqual(first['unconfirmedExecutions'], 1)
        result = self.restore('first', 'restored', first)
        self.assertEqual(result['cancelledPendingJobs'], 2)
        self.assertEqual(result['revokedSessions'], 1)
        self.assertEqual(result['invalidatedInvitations'], 1)
        self.assertEqual(result['unconfirmedExecutions'], 1)
        restored = self.root / 'restored'
        jobs = LocalJobs(restored / 'jobs.sqlite')
        self.assertEqual(jobs.get(running)['state'], 'CANCELLED')
        self.assertEqual(jobs.get(queued)['state'], 'CANCELLED')
        with jobs.connect() as db:
            execution = db.execute('SELECT stopped_at FROM job_executions WHERE job_id=? AND token=?',
                                   (running, claim['token'])).fetchone()
        self.assertIsNone(execution['stopped_at'])
        restored_auth = AuthStore(restored / 'auth.sqlite')
        self.assertIsNone(restored_auth.authenticate(session['sessionToken']))
        self.assertEqual([row['event'] for row in restored_auth.audit_events(2)],
                         ['restore_invitations_invalidated', 'restore_sessions_revoked'])
        with restored_auth.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM invitations WHERE used_at IS NULL').fetchone()[0], 0)
        self.assertIsNotNone(outstanding)
        self.assertEqual(self.auth.authenticate(session['sessionToken']), account)
        self.assertTrue(self.source.exists())
        env = {**os.environ, 'CUTFLOW_INSTANCE_ID': self.instance_id, 'CUTFLOW_RECOVERY_ID': 'f' * 32}
        denied = subprocess.run([sys.executable, '-m', 'apps.api.auth_admin', '--db', str(restored / 'auth.sqlite'),
                                 'issue-invitation', account], cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn(b'INSTANCE_RECOVERY_CHANGED', denied.stderr)
        env['CUTFLOW_RECOVERY_ID'] = result['recoveryId']
        allowed = subprocess.run([sys.executable, '-m', 'apps.api.auth_admin', '--db', str(restored / 'auth.sqlite'),
                                  'issue-invitation', account], cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(allowed.returncode, 0, allowed.stderr.decode(errors='replace'))
        env.update({'CUTFLOW_LOCAL_DB': str(restored / 'projects.sqlite'), 'CUTFLOW_JOBS_DB': str(restored / 'jobs.sqlite'),
                    'CUTFLOW_UPLOAD_DIR': str(restored / 'uploads'), 'CUTFLOW_ARTIFACT_DIR': str(restored / 'artifacts'),
                    'CUTFLOW_AUTH_DB': str(restored / 'auth.sqlite')})
        api = subprocess.run([sys.executable, '-c', 'import apps.api.main'], cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(api.returncode, 0, api.stderr.decode(errors='replace'))
        without_auth = {key: value for key, value in env.items() if key != 'CUTFLOW_AUTH_DB'}
        api = subprocess.run([sys.executable, '-c', 'import apps.api.main'], cwd=ROOT, env=without_auth, capture_output=True, timeout=20)
        self.assertNotEqual(api.returncode, 0)
        self.assertIn(b'INSTANCE_RECOVERY_AUTH_REQUIRED', api.stderr)
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RECOVERY_AUTH_REQUIRED'):
            create_backup(self.root / 'omitted-restored-auth', restored / 'projects.sqlite', restored / 'jobs.sqlite',
                          restored / 'uploads', restored / 'artifacts', None, self.instance_id,
                          result['recoveryId'], True, True)
        self.assertFalse((self.root / 'omitted-restored-auth').exists())
        worker = subprocess.run([sys.executable, str(ROOT / 'workers/media/local_worker.py'), str(restored / 'jobs.sqlite'),
                                 '--projects', str(restored / 'projects.sqlite'), '--uploads', str(restored / 'uploads'),
                                 '--artifacts', str(restored / 'artifacts')], cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(worker.returncode, 0, worker.stderr.decode(errors='replace'))
        self.assertEqual(jobs.get(running)['state'], 'CANCELLED')
        with jobs.connect() as db:
            self.assertIsNone(db.execute('SELECT stopped_at FROM job_executions WHERE job_id=?', (running,)).fetchone()[0])

    def test_restored_api_preserves_two_account_isolation_and_shared_material(self):
        owner_a, owner_b = self.auth.create_account(), self.auth.create_account()
        def upload_for(owner, data):
            upload = self.uploads.create(len(data), hashlib.sha256(data).hexdigest(), owner_id=owner)
            self.uploads.append(upload, 0, data, owner_id=owner)
            self.uploads.finish(upload, owner_id=owner)
            return upload
        source_a, source_b = upload_for(owner_a, b'account-a-source'), upload_for(owner_b, b'account-b-source')
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}]
        first = self.projects.create(sentences, [], 45000, '', upload_id=source_a, owner_id=owner_a)
        second = self.projects.create(sentences, [], 45000, '', upload_id=source_a, owner_id=owner_a)
        other = self.projects.create(sentences, [], 45000, '', upload_id=source_b, owner_id=owner_b)
        tool = [sys.executable, str(ROOT / 'workers/media/backup_admin.py')]
        def command(args):
            proc = subprocess.run([*tool, *args], cwd=ROOT, capture_output=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stdout.decode('utf-8', errors='replace'))
            return json.loads(proc.stdout.decode('utf-8'))
        backup_dir = self.root / 'accounts'
        restored = self.root / 'restored-accounts'
        backup = command(['create', str(backup_dir), '--projects', str(self.projects.database), '--jobs', str(self.jobs.database),
                          '--uploads', str(self.uploads.root), '--artifacts', str(self.artifacts), '--auth', str(self.auth.database),
                          '--instance-id', self.instance_id, '--confirm-offline'])
        anchor = ['--backup-id', backup['backupId'], '--manifest-sha256', backup['manifestSha256'], '--instance-id', self.instance_id]
        self.assertEqual(command(['verify', str(backup_dir), *anchor])['status'], 'verified')
        result = command(['restore', str(backup_dir), str(restored), *anchor, '--confirm'])
        self.assertTrue((restored / RESTORE_SENTINEL).exists())
        self.assertEqual(command(['verify-restored', str(restored), '--backup-id', backup['backupId'],
                                  '--recovery-id', result['recoveryId'], '--instance-id', self.instance_id,
                                  '--restored-manifest-sha256', result['restoredManifestSha256'],
                                  '--confirm-offline'])['status'], 'verified')
        auth = AuthStore(restored / 'auth.sqlite')
        invite_a, invite_b = auth.issue_invitation(owner_a), auth.issue_invitation(owner_b)
        env = {key: value for key, value in os.environ.items() if not key.startswith('CUTFLOW_')}
        env.update({'CUTFLOW_INSTANCE_ID': self.instance_id, 'CUTFLOW_RECOVERY_ID': result['recoveryId'],
                    'CUTFLOW_LOCAL_DB': str(restored / 'projects.sqlite'), 'CUTFLOW_JOBS_DB': str(restored / 'jobs.sqlite'),
                    'CUTFLOW_UPLOAD_DIR': str(restored / 'uploads'), 'CUTFLOW_ARTIFACT_DIR': str(restored / 'artifacts'),
                    'CUTFLOW_AUTH_DB': str(restored / 'auth.sqlite')})
        script = '''
import sys
from fastapi.testclient import TestClient
from apps.api.main import app
with TestClient(app) as a, TestClient(app) as b:
    for client, invite in ((a, sys.argv[1]), (b, sys.argv[2])):
        response = client.post('/api/local/session', headers={'X-Cutflow-Login':'1'}, json={'invitation':invite})
        assert response.status_code == 200, response.text
        client.headers.update({'Origin':'http://testserver', 'X-Cutflow-CSRF':response.json()['csrfToken']})
    assert a.get('/api/local/projects/'+sys.argv[3]).status_code == 200
    assert a.get('/api/local/projects/'+sys.argv[4]).status_code == 200
    assert b.get('/api/local/projects/'+sys.argv[3]).status_code == 404
    assert b.get('/api/local/projects/'+sys.argv[5]).status_code == 200
    assert b.get('/api/local/uploads/'+sys.argv[6]+'/media').status_code == 404
    assert a.get('/api/local/uploads/'+sys.argv[6]+'/media').content == b'account-a-source'
    assert b.get('/api/local/uploads/'+sys.argv[7]+'/media').content == b'account-b-source'
    assert a.delete('/api/local/projects/'+sys.argv[3], headers={'X-Cutflow-Confirm':'delete'}).status_code == 202
    assert a.get('/api/local/projects/'+sys.argv[4]).status_code == 200
    assert a.get('/api/local/uploads/'+sys.argv[6]+'/media').content == b'account-a-source'
    assert b.get('/api/local/deletions').json()['deletions'] == []
    app.state.auth = None
    assert a.get('/api/local/projects').status_code == 503
'''
        result = subprocess.run([sys.executable, '-c', script, invite_a, invite_b, first['id'], second['id'],
                                 other['id'], source_a, source_b], cwd=ROOT, env=env, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', errors='replace'))
        worker = [sys.executable, str(ROOT / 'workers/media/local_worker.py'), str(restored / 'jobs.sqlite'),
                  '--projects', str(restored / 'projects.sqlite'), '--uploads', str(restored / 'uploads'),
                  '--artifacts', str(restored / 'artifacts')]
        result = subprocess.run(worker, cwd=ROOT, env=env, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
        self.assertTrue((restored / 'uploads' / (source_a + '.bin')).is_file())
        self.assertTrue((restored / 'uploads' / (source_b + '.bin')).is_file())
        recovered_projects = LocalRevisions(restored / 'projects.sqlite')
        self.assertFalse(recovered_projects.project_needs_scrub(first['id']))
        self.assertIsNotNone(recovered_projects.get_project(second['id'], owner_a))
        invite = auth.issue_invitation(owner_a)
        delete_last = '''
import sys
from fastapi.testclient import TestClient
from apps.api.main import app
with TestClient(app) as c:
    response = c.post('/api/local/session', headers={'X-Cutflow-Login':'1'}, json={'invitation':sys.argv[1]})
    assert response.status_code == 200
    c.headers.update({'Origin':'http://testserver', 'X-Cutflow-CSRF':response.json()['csrfToken']})
    assert c.delete('/api/local/projects/'+sys.argv[2], headers={'X-Cutflow-Confirm':'delete'}).status_code == 202
'''
        result = subprocess.run([sys.executable, '-c', delete_last, invite, second['id']], cwd=ROOT,
                                env=env, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', errors='replace'))
        result = subprocess.run(worker, cwd=ROOT, env=env, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
        self.assertFalse((restored / 'uploads' / (source_a + '.bin')).exists())
        self.assertTrue((restored / 'uploads' / (source_b + '.bin')).is_file())
        self.assertIsNotNone(recovered_projects.get_project(other['id'], owner_b))

    def test_wal_database_is_snapshotted_and_cli_restores_to_new_directory(self):
        with closing(sqlite3.connect(self.projects.database)) as writer:
            self.assertEqual(writer.execute('PRAGMA journal_mode=WAL').fetchone()[0].lower(), 'wal')
            writer.execute('BEGIN')
            writer.execute('SELECT count(*) FROM projects').fetchone()
            added = self.projects.create([{'id': 's2', 'startMs': 0, 'endMs': 45000, 'text': 'WAL 原话'}], [], 45000, '')
            self.assertTrue(Path(str(self.projects.database) + '-wal').exists())
            args = [sys.executable, str(ROOT / 'workers/media/backup_admin.py')]
            created = subprocess.run([*args, 'create', str(self.root / 'wal-backup'), '--projects', str(self.projects.database),
                '--jobs', str(self.jobs.database), '--uploads', str(self.uploads.root), '--artifacts', str(self.artifacts),
                '--auth', str(self.auth.database), '--instance-id', self.instance_id, '--confirm-offline'],
                cwd=ROOT, capture_output=True, timeout=20)
            self.assertEqual(created.returncode, 0, created.stdout.decode('utf-8', errors='replace'))
            anchor = json.loads(created.stdout)
            common = ['--backup-id', anchor['backupId'], '--manifest-sha256', anchor['manifestSha256'],
                      '--instance-id', self.instance_id]
            checked = subprocess.run([*args, 'verify', str(self.root / 'wal-backup'), *common],
                                     cwd=ROOT, capture_output=True, timeout=20)
            self.assertEqual(checked.returncode, 0, checked.stdout.decode('utf-8', errors='replace'))
            restored = subprocess.run([*args, 'restore', str(self.root / 'wal-backup'), str(self.root / 'wal-restore'),
                                       *common, '--confirm'], cwd=ROOT, capture_output=True, timeout=20)
            self.assertEqual(restored.returncode, 0, restored.stdout.decode('utf-8', errors='replace'))
            restore_result = json.loads(restored.stdout)
            self.assertNotEqual(restore_result['recoveryId'], anchor['backupId'])
            output = self.root / 'wal-restore'
            verified = subprocess.run([*args, 'verify-restored', str(output), '--backup-id', anchor['backupId'],
                '--recovery-id', restore_result['recoveryId'], '--instance-id', self.instance_id,
                '--restored-manifest-sha256', restore_result['restoredManifestSha256'],
                '--confirm-offline'], cwd=ROOT, capture_output=True, timeout=20)
            self.assertEqual(verified.returncode, 0, verified.stdout.decode('utf-8', errors='replace'))
            recovered = LocalRevisions(output / 'projects.sqlite')
            self.assertIn('WAL 原话', str(recovered.get_project(added['id'])))
            check = subprocess.run([sys.executable, str(ROOT / 'workers/media/instance_admin.py'), 'check',
                '--projects', str(output / 'projects.sqlite'), '--jobs', str(output / 'jobs.sqlite'),
                '--uploads', str(output / 'uploads'), '--artifacts', str(output / 'artifacts'),
                '--auth', str(output / 'auth.sqlite'), '--expected-id', self.instance_id,
                '--expected-recovery-id', restore_result['recoveryId']], cwd=ROOT, capture_output=True, timeout=20)
            self.assertEqual(check.returncode, 0, check.stdout.decode('utf-8', errors='replace'))
            self.assertEqual(json.loads(check.stdout)['recoveryId'], restore_result['recoveryId'])

    def test_restore_rechecks_archive_during_copy_and_leaves_guard_on_change(self):
        first = self.create('first')
        original = backup_admin._copy_file
        changed = False
        def alter_archive(source, target, expected):
            nonlocal changed
            original(source, target, expected)
            if not changed:
                (self.root / 'first' / 'data' / 'artifacts' / MARKER).write_text('changed', encoding='utf-8')
                changed = True
        with patch.object(backup_admin, '_copy_file', side_effect=alter_archive):
            with self.assertRaisesRegex(BackupError, 'BACKUP_(SOURCE_CHANGED|CONTENT_MISMATCH)'):
                self.restore('first', 'partial', first)
        self.assertTrue((self.root / 'partial' / RESTORE_SENTINEL).exists())
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RESTORE_INCOMPLETE'):
            verify_expected(self.restored_items(self.root / 'partial'), self.instance_id, first['backupId'])

    def test_linked_source_is_rejected_and_existing_restore_is_never_overwritten(self):
        old = self.artifacts / 'link-like'
        old.write_text('private', encoding='utf-8')
        original = backup_admin._linked
        with patch.object(backup_admin, '_linked', side_effect=lambda p: p == old or original(p)):
            with self.assertRaisesRegex(BackupError, 'BACKUP_LINK_REFUSED'):
                self.create('linked')
        old.unlink()
        first = self.create('first')
        destination = self.root / 'existing'
        destination.mkdir()
        keep = destination / 'keep.txt'
        keep.write_text('preserve', encoding='utf-8')
        with self.assertRaisesRegex(BackupError, 'RESTORE_DESTINATION_INVALID'):
            self.restore('first', 'existing', first)
        self.assertEqual(keep.read_text(encoding='utf-8'), 'preserve')

    def test_incomplete_parent_cannot_contain_new_backup_or_restore(self):
        first = self.create('first')
        parent = self.root / 'incomplete-parent'
        parent.mkdir()
        (parent / RESTORE_SENTINEL).write_text('incomplete', encoding='ascii')
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RESTORE_INCOMPLETE'):
            create_backup(parent / 'backup', self.projects.database, self.jobs.database, self.uploads.root,
                          self.artifacts, self.auth.database, self.instance_id, None, True)
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RESTORE_INCOMPLETE'):
            restore_backup(self.root / 'first', parent / 'restore', first['backupId'], first['manifestSha256'],
                           self.instance_id, True)
        self.assertFalse((parent / 'backup').exists())
        self.assertFalse((parent / 'restore').exists())

    def test_restore_interruption_blocks_startup_and_never_overwrites_target(self):
        first = self.create('first')
        target = self.root / 'interrupted'
        script = '''
import os, sys
from pathlib import Path
import backup_admin
original = backup_admin._stamp_recovery
def stop_after_one(items, backup_id, has_auth):
    original(items[:1], backup_id, has_auth)
    os._exit(73)
backup_admin._stamp_recovery = stop_after_one
backup_admin.restore_backup(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5], True)
'''
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'apps/api') + os.pathsep + str(ROOT / 'workers/media')}
        result = subprocess.run([sys.executable, '-c', script, str(self.root / 'first'), str(target),
                                 first['backupId'], first['manifestSha256'], self.instance_id],
                                cwd=ROOT, env=env, timeout=20)
        self.assertEqual(result.returncode, 73)
        self.assertTrue((target / RESTORE_SENTINEL).is_file())
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RESTORE_INCOMPLETE'):
            verify_expected(self.restored_items(target), self.instance_id, first['backupId'])
        with self.assertRaisesRegex(BackupError, 'RESTORE_DESTINATION_INVALID'):
            self.restore('first', 'interrupted', first)
        env.update({'CUTFLOW_INSTANCE_ID': self.instance_id, 'CUTFLOW_RECOVERY_ID': first['backupId'],
                    'CUTFLOW_LOCAL_DB': str(target / 'projects.sqlite'), 'CUTFLOW_JOBS_DB': str(target / 'jobs.sqlite'),
                    'CUTFLOW_UPLOAD_DIR': str(target / 'uploads'), 'CUTFLOW_ARTIFACT_DIR': str(target / 'artifacts'),
                    'CUTFLOW_AUTH_DB': str(target / 'auth.sqlite')})
        api = subprocess.run([sys.executable, '-c', 'import apps.api.main'], cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertNotEqual(api.returncode, 0)
        self.assertIn(b'INSTANCE_RESTORE_INCOMPLETE', api.stderr)
        self.assertTrue(self.source.exists())

    def test_interruption_after_credential_revocation_keeps_original_and_allows_fresh_restore(self):
        account = self.auth.create_account()
        self.auth.redeem_invitation(self.auth.issue_invitation(account))
        self.auth.issue_invitation(account)
        backup = self.create('before-credential-interruption')
        target = self.root / 'credential-interruption'
        script = '''
import os, sys
from pathlib import Path
import backup_admin
backup_admin._validate_restore_barriers = lambda *args: os._exit(73)
backup_admin.restore_backup(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5], True)
'''
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'apps/api') + os.pathsep + str(ROOT / 'workers/media')}
        proc = subprocess.run([sys.executable, '-c', script, str(self.root / 'before-credential-interruption'),
                               str(target), backup['backupId'], backup['manifestSha256'], self.instance_id],
                              cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 73)
        self.assertTrue((target / RESTORE_SENTINEL).exists())
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RESTORE_INCOMPLETE'):
            verify_expected(self.restored_items(target), self.instance_id, backup['backupId'])
        for database, active in ((self.auth.database, 1), (target / 'auth.sqlite', 0)):
            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM sessions WHERE revoked_at IS NULL').fetchone()[0], active)
                self.assertEqual(db.execute('SELECT count(*) FROM invitations WHERE used_at IS NULL').fetchone()[0], active)
        recovered = self.restore('before-credential-interruption', 'credential-retry', backup)
        self.assertEqual(recovered['revokedSessions'], 1)
        self.assertEqual(recovered['invalidatedInvitations'], 1)
        verify_expected(self.restored_items(self.root / 'credential-retry'), self.instance_id, recovered['recoveryId'])

    def test_restored_data_stays_locked_until_verified_with_independent_digest(self):
        first = self.create('first')
        target = self.root / 'awaiting'
        result = restore_backup(self.root / 'first', target, first['backupId'], first['manifestSha256'], self.instance_id, True)
        self.assertEqual(result['status'], 'awaiting_verification')
        self.assertTrue((target / RESTORE_SENTINEL).exists())
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RESTORE_INCOMPLETE'):
            verify_expected(self.restored_items(target), self.instance_id, result['recoveryId'])
        with self.assertRaisesRegex(BackupError, 'RESTORE_MANIFEST_MISMATCH'):
            verify_restored(target, first['backupId'], self.instance_id, result['recoveryId'], 'f' * 64, True)
        with self.assertRaisesRegex(BackupError, 'RESTORE_MANIFEST_INVALID'):
            verify_restored(target, first['backupId'], self.instance_id, 'e' * 32, result['restoredManifestSha256'], True)
        self.assertTrue((target / RESTORE_SENTINEL).exists())
        verified = verify_restored(target, first['backupId'], self.instance_id, result['recoveryId'], result['restoredManifestSha256'], True)
        self.assertEqual(verified['status'], 'verified')
        self.assertFalse((target / RESTORE_SENTINEL).exists())
        verify_expected(self.restored_items(target), self.instance_id, result['recoveryId'])
        self.assertEqual(verify_restored(target, first['backupId'], self.instance_id,
                                         result['recoveryId'], result['restoredManifestSha256'], True)['status'], 'verified')

    def test_failed_task_fencing_never_unlocks_restored_directory(self):
        self.jobs.create('preview', {'projectId': self.project['id'], 'source': str(self.source)})
        first = self.create('first')
        target = self.root / 'unfenced'
        with patch.object(LocalJobs, 'cancel', return_value=False):
            with self.assertRaisesRegex(BackupError, 'RESTORE_PENDING_TASKS'):
                restore_backup(self.root / 'first', target, first['backupId'], first['manifestSha256'], self.instance_id, True)
        self.assertTrue((target / RESTORE_SENTINEL).exists())
        with self.assertRaisesRegex(InstanceError, 'INSTANCE_RESTORE_INCOMPLETE'):
            verify_expected(self.restored_items(target), self.instance_id, first['backupId'])

    def test_lost_restore_receipt_is_not_accepted_as_an_independent_anchor(self):
        first = self.create('first')
        target = self.root / 'lost-receipt'
        script = '''
import os, sys
from pathlib import Path
from backup_admin import restore_backup
restore_backup(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5], True)
os._exit(73)
'''
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'apps/api') + os.pathsep + str(ROOT / 'workers/media')}
        result = subprocess.run([sys.executable, '-c', script, str(self.root / 'first'), str(target),
                                 first['backupId'], first['manifestSha256'], self.instance_id],
                                cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 73)
        self.assertEqual(result.stdout, b'')
        self.assertTrue((target / RESTORE_SENTINEL).exists())
        with self.assertRaisesRegex(BackupError, 'RESTORE_EXPECTED_DIGEST_REQUIRED'):
            verify_restored(target, first['backupId'], self.instance_id, first['backupId'], '', True)
        with self.assertRaisesRegex(BackupError, 'RESTORE_DESTINATION_INVALID'):
            self.restore('first', 'lost-receipt', first)
        recovered = self.restore('first', 'retry-new', first)
        self.assertEqual(verify_restored(self.root / 'retry-new', first['backupId'], self.instance_id,
                                         recovered['recoveryId'], recovered['restoredManifestSha256'], True)['status'], 'verified')

    def test_verify_receipt_lost_after_unlock_can_be_safely_retried(self):
        backup = self.create('first')
        target = self.root / 'awaiting'
        result = restore_backup(self.root / 'first', target, backup['backupId'], backup['manifestSha256'],
                                self.instance_id, True)
        script = '''
import os, sys
from pathlib import Path
from backup_admin import verify_restored, RESTORE_SENTINEL
original = Path.unlink
def interrupt(path, *args, **kwargs):
    value = original(path, *args, **kwargs)
    if path.name == RESTORE_SENTINEL:
        os._exit(73)
    return value
Path.unlink = interrupt
verify_restored(Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], True)
'''
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'apps/api') + os.pathsep + str(ROOT / 'workers/media')}
        proc = subprocess.run([sys.executable, '-c', script, str(target), backup['backupId'], self.instance_id,
                               result['recoveryId'], result['restoredManifestSha256']], cwd=ROOT, env=env,
                              capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 73)
        self.assertEqual(proc.stdout, b'')
        self.assertFalse((target / RESTORE_SENTINEL).exists())
        verified = verify_restored(target, backup['backupId'], self.instance_id, result['recoveryId'],
                                   result['restoredManifestSha256'], True)
        self.assertEqual(verified['status'], 'verified')
        verify_expected(self.restored_items(target), self.instance_id, result['recoveryId'])

    def test_tampering_wrong_anchor_extra_files_and_unsafe_paths_fail(self):
        first = self.create('first')
        backup = self.root / 'first'
        with self.assertRaisesRegex(BackupError, 'BACKUP_EXPECTED_ID_REQUIRED'):
            inspect_backup(backup, '', first['manifestSha256'], self.instance_id)
        with self.assertRaisesRegex(BackupError, 'BACKUP_MANIFEST_MISMATCH'):
            inspect_backup(backup, first['backupId'], 'f' * 64, self.instance_id)
        (backup / 'data' / 'uploads' / 'extra.bin').write_bytes(b'extra')
        with self.assertRaisesRegex(BackupError, 'BACKUP_CONTENT_MISMATCH'):
            self.inspect('first', first)
        (backup / 'data' / 'uploads' / 'extra.bin').unlink()
        manifest_path = backup / 'manifest.json'
        doc = json.loads(manifest_path.read_text(encoding='utf-8'))
        doc['files'].append({'path': '../outside', 'size': 0, 'sha256': hashlib.sha256(b'').hexdigest()})
        raw = json.dumps(doc, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
        manifest_path.write_bytes(raw)
        with self.assertRaisesRegex(BackupError, 'BACKUP_PATH_INVALID'):
            inspect_backup(backup, first['backupId'], hashlib.sha256(raw).hexdigest(), self.instance_id)
        self.assertFalse((self.root / 'outside').exists())

    def test_busy_database_and_file_changes_abort_without_publishing_backup(self):
        with closing(sqlite3.connect(self.projects.database, timeout=1)) as db:
            db.execute('BEGIN IMMEDIATE')
            with self.assertRaisesRegex(BackupError, 'BACKUP_DATABASE_BUSY'):
                self.create('busy')
            self.assertFalse((self.root / 'busy').exists())
            db.rollback()
        original = backup_admin._copy_file
        changed = False
        def modify_after_copy(source, target, expected):
            nonlocal changed
            original(source, target, expected)
            if source == self.source and not changed:
                source.write_bytes(b'changed while backing up')
                changed = True
        with patch.object(backup_admin, '_copy_file', side_effect=modify_after_copy):
            with self.assertRaisesRegex(BackupError, 'BACKUP_SOURCE_CHANGED'):
                self.create('changed')
        self.assertTrue((self.root / 'changed' / BACKUP_SENTINEL).exists())
        with self.assertRaisesRegex(BackupError, 'BACKUP_INCOMPLETE'):
            inspect_backup(self.root / 'changed', 'a' * 32, 'b' * 64, self.instance_id)

    def test_real_concurrent_writers_are_blocked_until_backup_finishes(self):
        ready, proceed = self.root / 'ready', self.root / 'proceed'
        target = self.root / 'concurrent'
        script = '''
import json, sys, time
from pathlib import Path
import backup_admin
original = backup_admin._snapshot_db
def pause(source, target):
    Path(sys.argv[4]).touch()
    while not Path(sys.argv[5]).exists(): time.sleep(.02)
    return original(source, target)
backup_admin._snapshot_db = pause
root = Path(sys.argv[1])
print(json.dumps(backup_admin.create_backup(Path(sys.argv[2]), root/'projects.sqlite', root/'jobs.sqlite',
    root/'uploads', root/'artifacts', root/'auth.sqlite', sys.argv[3], None, True)), flush=True)
'''
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'apps/api') + os.pathsep + str(ROOT / 'workers/media')}
        proc = subprocess.Popen([sys.executable, '-c', script, str(self.live), str(target), self.instance_id,
                                 str(ready), str(proceed)], cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        deadline = time.monotonic() + 15
        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(ready.exists(), 'backup did not reach the locked snapshot stage')
        for path in (self.projects.database, self.jobs.database, self.uploads.root / 'uploads.sqlite', self.auth.database):
            with self.subTest(database=path), closing(sqlite3.connect(path, timeout=.1)) as writer:
                with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                    writer.execute('BEGIN IMMEDIATE')
        proceed.touch()
        stdout, stderr = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 0, stderr.decode(errors='replace'))
        anchor = json.loads(stdout)
        self.assertEqual(self.inspect('concurrent', anchor)['backupId'], anchor['backupId'])
        for path in (self.projects.database, self.jobs.database, self.uploads.root / 'uploads.sqlite', self.auth.database):
            with closing(sqlite3.connect(path, timeout=1)) as writer:
                writer.execute('BEGIN IMMEDIATE')
                writer.rollback()

    def test_snapshot_destination_lock_has_a_bounded_failure_and_retry(self):
        ready, proceed = self.root / 'ready', self.root / 'proceed'
        target = self.root / 'blocked-destination'
        script = '''
import sys, time
from pathlib import Path
import backup_admin
backup_admin.SNAPSHOT_BUSY_TIMEOUT_SECONDS = .4
original = backup_admin.sqlite3.connect
def connect(path, *args, **kwargs):
    if str(path) == str(Path(sys.argv[2])/'data'/'projects.sqlite'):
        Path(sys.argv[4]).touch()
        while not Path(sys.argv[5]).exists(): time.sleep(.02)
    return original(path, *args, **kwargs)
backup_admin.sqlite3.connect = connect
root = Path(sys.argv[1])
try:
    backup_admin.create_backup(Path(sys.argv[2]), root/'projects.sqlite', root/'jobs.sqlite',
        root/'uploads', root/'artifacts', root/'auth.sqlite', sys.argv[3], None, True)
except backup_admin.BackupError as exc:
    print(str(exc), flush=True)
    sys.exit(42)
'''
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'apps/api') + os.pathsep + str(ROOT / 'workers/media')}
        proc = subprocess.Popen([sys.executable, '-c', script, str(self.live), str(target), self.instance_id,
                                 str(ready), str(proceed)], cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        deadline = time.monotonic() + 15
        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(ready.exists(), 'backup did not create the snapshot destination')
        with closing(sqlite3.connect(target / 'data' / 'projects.sqlite')) as locker:
            locker.execute('BEGIN EXCLUSIVE')
            proceed.touch()
            stdout, stderr = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 42, stderr.decode(errors='replace'))
            self.assertIn(b'BACKUP_DATABASE_BUSY', stdout)
            locker.rollback()
        self.assertTrue((target / BACKUP_SENTINEL).exists())
        with self.assertRaisesRegex(BackupError, 'BACKUP_INCOMPLETE'):
            inspect_backup(target, 'a' * 32, 'b' * 64, self.instance_id)
        recovered = self.create('after-destination-lock')
        self.assertEqual(self.inspect('after-destination-lock', recovered)['backupId'], recovered['backupId'])

    def test_file_changed_by_another_process_during_backup_is_rejected(self):
        ready, proceed = self.root / 'ready', self.root / 'proceed'
        target = self.root / 'changed-by-process'
        script = '''
import sys, time
from pathlib import Path
import backup_admin
original = backup_admin._snapshot_db
def pause(source, target):
    Path(sys.argv[4]).touch()
    while not Path(sys.argv[5]).exists(): time.sleep(.02)
    return original(source, target)
backup_admin._snapshot_db = pause
root = Path(sys.argv[1])
try:
    backup_admin.create_backup(Path(sys.argv[2]), root/'projects.sqlite', root/'jobs.sqlite',
        root/'uploads', root/'artifacts', root/'auth.sqlite', sys.argv[3], None, True)
except backup_admin.BackupError as exc:
    print(str(exc), flush=True)
    sys.exit(42)
'''
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'apps/api') + os.pathsep + str(ROOT / 'workers/media')}
        proc = subprocess.Popen([sys.executable, '-c', script, str(self.live), str(target), self.instance_id,
                                 str(ready), str(proceed)], cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        deadline = time.monotonic() + 15
        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(ready.exists(), 'backup did not reach the snapshot stage')
        original = self.source.read_bytes()
        self.source.write_bytes(b'x' * len(original))
        proceed.touch()
        stdout, stderr = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 42, stderr.decode(errors='replace'))
        self.assertIn(b'BACKUP_SOURCE_CHANGED', stdout)
        self.assertTrue((target / BACKUP_SENTINEL).exists())
        self.source.write_bytes(original)
        recovered = self.create('after-file-change')
        self.assertEqual(self.inspect('after-file-change', recovered)['backupId'], recovered['backupId'])

    def test_crashed_backup_keeps_incomplete_marker_and_releases_database_locks(self):
        target = self.root / 'crashed-backup'
        script = '''
import os, sys
from pathlib import Path
import backup_admin
original = backup_admin._snapshot_db
def stop_after_first(source, target):
    original(source, target)
    os._exit(73)
backup_admin._snapshot_db = stop_after_first
root, target, instance_id = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
backup_admin.create_backup(target, root / 'projects.sqlite', root / 'jobs.sqlite', root / 'uploads',
                           root / 'artifacts', root / 'auth.sqlite', instance_id, None, True)
'''
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'apps/api') + os.pathsep + str(ROOT / 'workers/media')}
        result = subprocess.run([sys.executable, '-c', script, str(self.live), str(target), self.instance_id],
                                cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 73)
        self.assertTrue((target / BACKUP_SENTINEL).exists())
        with self.assertRaisesRegex(BackupError, 'BACKUP_INCOMPLETE'):
            inspect_backup(target, 'a' * 32, 'b' * 64, self.instance_id)
        recovered = self.create('after-crash')
        self.assertEqual(self.inspect('after-crash', recovered)['backupId'], recovered['backupId'])
        self.assertTrue(self.source.exists())

    def test_lost_backup_receipt_is_not_treated_as_a_trusted_anchor(self):
        target = self.root / 'lost-backup-receipt'
        script = '''
import os, sys
from pathlib import Path
from backup_admin import create_backup
root, target, instance_id = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
create_backup(target, root / 'projects.sqlite', root / 'jobs.sqlite', root / 'uploads',
              root / 'artifacts', root / 'auth.sqlite', instance_id, None, True)
os._exit(73)
'''
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'apps/api') + os.pathsep + str(ROOT / 'workers/media')}
        result = subprocess.run([sys.executable, '-c', script, str(self.live), str(target), self.instance_id],
                                cwd=ROOT, env=env, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 73)
        self.assertEqual(result.stdout, b'')
        self.assertFalse((target / BACKUP_SENTINEL).exists())
        with self.assertRaisesRegex(BackupError, 'BACKUP_EXPECTED_DIGEST_REQUIRED'):
            inspect_backup(target, 'a' * 32, '', self.instance_id)
        recovered = self.create('new-backup-after-lost-receipt')
        self.assertEqual(self.inspect('new-backup-after-lost-receipt', recovered)['backupId'], recovered['backupId'])


if __name__ == '__main__':
    unittest.main()
