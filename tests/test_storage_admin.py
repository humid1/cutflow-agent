import json
import os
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
sys.path.insert(0, str(ROOT / 'workers/media'))
from local_jobs import LocalJobs
from local_revisions import LocalRevisions, CLEANUP_ASSOCIATION_RETENTION_SECONDS
from local_uploads import LocalUploads
from instance_identity import bind, components
import local_worker
import storage_admin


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
        identity = bind(components(self.projects_db, self.jobs_db, self.uploads_db.parent, self.artifacts))
        env = patch.dict(os.environ, {'CUTFLOW_INSTANCE_ID': identity, 'CUTFLOW_RECOVERY_ID': ''})
        env.start()
        self.addCleanup(env.stop)

    def cli(self, *args):
        result = subprocess.run([sys.executable, str(ROOT / 'workers/media/storage_admin.py'), *args],
                                cwd=ROOT, capture_output=True, timeout=15,
                                env={**os.environ, 'PYTHONIOENCODING': 'cp1252'})
        return subprocess.CompletedProcess(result.args, result.returncode,
            result.stdout.decode('utf-8', errors='strict'), result.stderr.decode('utf-8', errors='strict'))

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
        self.assertIn('仅检查', report['note'])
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
        self.assertTrue(report['checkedDataClear'])
        self.assertTrue(report['verificationComplete'])
        self.assertEqual(report['association']['status'], 'retained')
        self.assertTrue(report['association']['hasUpload'])
        self.assertEqual(report['knownResiduals'], [])
        auto = self.cli('verify-project', str(self.projects_db), project['id'],
                        '--jobs-db', str(self.jobs_db), '--uploads-db', str(self.uploads_db),
                        '--artifacts', str(self.artifacts), '--require-clear')
        self.assertEqual(auto.returncode, 0, auto.stdout)
        self.assertEqual(json.loads(auto.stdout)['upload']['uploadId'], upload)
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

    def test_orphaned_upload_integrity_records_prevent_clearance(self):
        data = b'private original video'
        upload = self.uploads.create(len(data), __import__('hashlib').sha256(data).hexdigest())
        self.uploads.append(upload, 0, data)
        self.uploads.finish(upload)
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}],
                                        [], 45000, '', upload_id=upload)
        self.revisions.begin_deletion(project['id'])
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        # Simulate an older writer deleting the upload while foreign keys were disabled.
        with closing(sqlite3.connect(self.uploads_db)) as db:
            db.execute('INSERT INTO upload_integrity VALUES (?,0)', (upload,))
            db.execute('INSERT INTO upload_integrity_segments VALUES (?,?,?,?)', (upload, 0, 1, 'a' * 64))
            db.commit()
        report = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db,
                                               self.uploads_db, None, self.artifacts)
        self.assertFalse(report['knownDataCleared'])
        self.assertIn('upload_data', report['knownResiduals'])
        self.assertEqual(report['upload']['integrityRows'], 1)
        self.assertEqual(report['upload']['integritySegments'], 1)
        self.assertFalse(self.uploads.erase_retired(upload))
        with closing(sqlite3.connect(self.uploads_db)) as db:
            db.execute('DROP TABLE upload_integrity_segments')
            db.execute('DELETE FROM upload_integrity WHERE upload_id=?', (upload,))
            db.commit()
        incomplete = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db,
                                                   self.uploads_db, None, self.artifacts)
        self.assertIsNone(incomplete['knownDataCleared'])
        self.assertIn('upload_integrity_schema_incomplete', incomplete['unverifiedChecks'])

    def test_incomplete_checks_unknown_projects_and_orphan_artifacts_never_report_cleared(self):
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        self.revisions.begin_deletion(project['id'])
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        partial = storage_admin.verify_project(self.projects_db, project['id'])
        self.assertIsNone(partial['knownDataCleared'])
        self.assertIn('jobs_db_not_provided', partial['unverifiedChecks'])
        self.assertTrue(partial['upload']['notApplicable'])
        self.assertNotIn('uploads_db_not_provided', partial['unverifiedChecks'])
        self.assertIn('artifacts_directory_not_provided', partial['unverifiedChecks'])
        strict = self.cli('verify-project', str(self.projects_db), project['id'], '--require-clear')
        self.assertEqual(strict.returncode, 1)
        self.assertIsNone(json.loads(strict.stdout)['knownDataCleared'])
        unknown = storage_admin.verify_project(self.projects_db, 'a' * 32, self.jobs_db,
                                               self.uploads_db, 'b' * 32, self.artifacts)
        self.assertIsNone(unknown['knownDataCleared'])
        self.assertIn('project_not_found', unknown['unverifiedChecks'])
        orphan = self.artifacts / f'{"c" * 32}-{"d" * 32}.mp4'
        orphan.write_bytes(b'private artifact')
        (self.artifacts / 'unknown.tmp').write_bytes(b'unrecognized')
        report = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db,
                                              self.uploads_db, 'b' * 32, self.artifacts)
        self.assertIsNone(report['knownDataCleared'])
        self.assertEqual(report['jobs']['unattributedArtifactCount'], 1)
        self.assertEqual(report['jobs']['unrecognizedEntryCount'], 1)
        self.assertIn('unattributed_artifacts', report['unverifiedChecks'])
        self.assertIn('unrecognized_artifact_entries', report['unverifiedChecks'])
        unavailable = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db,
                                                   self.uploads_db, 'b' * 32, self.root / 'missing')
        self.assertIn('artifacts_directory_unavailable', unavailable['unverifiedChecks'])

    def test_shared_association_is_retained_and_resolves_after_last_reference(self):
        data = b'shared source'
        upload = self.uploads.create(len(data), __import__('hashlib').sha256(data).hexdigest(), owner_id='a' * 32)
        self.uploads.append(upload, 0, data, owner_id='a' * 32)
        self.uploads.finish(upload, owner_id='a' * 32)
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}]
        first = self.revisions.create(sentences, [], 45000, '', upload_id=upload, owner_id='a' * 32)
        second = self.revisions.create(sentences, [], 45000, '', upload_id=upload, owner_id='a' * 32)
        self.revisions.begin_deletion(first['id'], owner_id='a' * 32)
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        retained = storage_admin.verify_project(self.projects_db, first['id'], self.jobs_db, self.uploads_db,
                                                artifacts=self.artifacts)
        self.assertEqual(retained['association']['status'], 'retained')
        self.assertEqual(retained['upload']['uploadId'], upload)
        self.assertEqual(retained['upload']['activeProjectReferences'], 1)
        self.assertIn('upload_has_active_project_references', retained['unverifiedChecks'])
        self.assertFalse(retained['knownDataCleared'])
        self.assertTrue(self.uploads.completed_path(upload, 'a' * 32).exists())
        wrong = storage_admin.verify_project(self.projects_db, first['id'], self.jobs_db, self.uploads_db,
                                             'f' * 32, self.artifacts)
        self.assertIn('upload_id_does_not_match_project', wrong['unverifiedChecks'])
        self.assertEqual(wrong['upload']['uploadId'], upload)
        self.revisions.begin_deletion(second['id'], owner_id='a' * 32)
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        for project in (first, second):
            report = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db, self.uploads_db,
                                                  artifacts=self.artifacts)
            self.assertTrue(report['knownDataCleared'], report)
            self.assertEqual(report['upload']['activeProjectReferences'], 0)
            self.assertFalse(report['upload']['fileExists'])
        wrong_after = storage_admin.verify_project(self.projects_db, first['id'], self.jobs_db, self.uploads_db,
                                                   'f' * 32, self.artifacts)
        self.assertIsNone(wrong_after['knownDataCleared'])
        self.assertIn('upload_id_does_not_match_project', wrong_after['unverifiedChecks'])
        self.assertEqual(wrong_after['upload']['uploadId'], upload)
        self.assertEqual(self.revisions.deletion_receipts(owner_id='b' * 32)['deletions'], [])
        receipts = self.revisions.deletion_receipts(owner_id='a' * 32)['deletions']
        self.assertTrue(all(item['state'] == 'RESIDUAL_REVIEW' for item in receipts))
        self.assertNotIn(upload, str(receipts))

    def test_no_upload_association_needs_no_upload_database(self):
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        self.revisions.begin_deletion(project['id'])
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        report = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db, artifacts=self.artifacts)
        self.assertEqual(report['association']['status'], 'retained')
        self.assertFalse(report['association']['hasUpload'])
        self.assertTrue(report['upload']['notApplicable'])
        self.assertTrue(report['knownDataCleared'], report)

    def test_stale_cleanup_observation_is_reported_as_residual(self):
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        self.revisions.begin_deletion(project['id'])
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        with self.revisions.connect() as db:
            db.execute("INSERT INTO project_cleanup_observations VALUES (?, 'CLEANUP_ERROR', unixepoch())", (project['id'],))
        report = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db, artifacts=self.artifacts)
        self.assertEqual(report['project']['cleanupObservations'], 1)
        self.assertIn('project_data', report['knownResiduals'])
        self.assertFalse(report['knownDataCleared'])

    def test_expired_and_legacy_associations_stay_unknown(self):
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        self.revisions.begin_deletion(project['id'])
        other = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '另一账号'}], [], 45000, '', owner_id='b' * 32)
        self.revisions.begin_deletion(other['id'], owner_id='b' * 32)
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        with self.revisions.connect() as db:
            row = db.execute('SELECT recorded_at,expires_at FROM project_cleanup_associations WHERE project_id=?', (project['id'],)).fetchone()
            self.assertEqual(row['expires_at'] - row['recorded_at'], CLEANUP_ASSOCIATION_RETENTION_SECONDS)
            other_expires = db.execute('SELECT expires_at FROM project_cleanup_associations WHERE project_id=?', (other['id'],)).fetchone()[0]
            db.execute('UPDATE project_cleanup_associations SET recorded_at=unixepoch()-?, expires_at=unixepoch()-1 WHERE project_id=?',
                       (CLEANUP_ASSOCIATION_RETENTION_SECONDS + 1, project['id']))
        expired = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db, artifacts=self.artifacts)
        self.assertIsNone(expired['knownDataCleared'])
        self.assertEqual(expired['association']['status'], 'expired')
        self.assertIn('cleanup_association_expired', expired['unverifiedChecks'])
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        with self.revisions.connect() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM project_cleanup_associations WHERE project_id=?', (project['id'],)).fetchone())
        other_report = storage_admin.verify_project(self.projects_db, other['id'], self.jobs_db, artifacts=self.artifacts)
        self.assertTrue(other_report['knownDataCleared'], other_report)
        self.assertEqual(other_report['association']['expiresAt'], other_expires)
        legacy = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db, self.uploads_db,
                                              'a' * 32, self.artifacts)
        self.assertIsNone(legacy['knownDataCleared'])
        self.assertIn('original_upload_association_unknown', legacy['unverifiedChecks'])
        self.assertEqual(legacy['association']['status'], 'unknown')

    def test_legacy_database_without_association_table_is_unknown_not_migrated(self):
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        self.revisions.begin_deletion(project['id'])
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        with self.revisions.connect() as db:
            db.execute('DROP TABLE project_cleanup_associations')
        report = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db, self.uploads_db,
                                              'a' * 32, self.artifacts)
        self.assertIsNone(report['knownDataCleared'])
        self.assertEqual(report['association']['status'], 'unknown')
        self.assertIn('original_upload_association_unknown', report['unverifiedChecks'])
        with self.revisions.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_cleanup_associations'").fetchone())

    def test_foreign_upload_owner_is_reported_as_inconsistent(self):
        data = b'other account media'
        upload = self.uploads.create(len(data), __import__('hashlib').sha256(data).hexdigest(), owner_id='b' * 32)
        self.uploads.append(upload, 0, data, owner_id='b' * 32)
        self.uploads.finish(upload, owner_id='b' * 32)
        # Bypass the API deliberately to emulate inconsistent local databases.
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '',
                                        upload_id=upload, owner_id='a' * 32)
        report = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db, self.uploads_db,
                                              artifacts=self.artifacts)
        self.assertIn('upload_owner_mismatch', report['unverifiedChecks'])
        self.assertFalse(report['knownDataCleared'])
        self.assertFalse(report['verificationComplete'])

    def test_failed_scrub_rolls_back_association_and_preserves_project_data(self):
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '私密原话'}], [], 45000, '')
        self.revisions.begin_deletion(project['id'])
        with self.revisions.connect() as db:
            db.execute("CREATE TRIGGER fail_scrub BEFORE UPDATE OF scrubbed_at ON projects BEGIN SELECT RAISE(ABORT, 'injected'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.revisions.scrub_project_data(project['id'])
        with self.revisions.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM project_cleanup_associations WHERE project_id=?', (project['id'],)).fetchone()[0], 0)
            row = db.execute('SELECT transcript,scrubbed_at FROM projects WHERE id=?', (project['id'],)).fetchone()
            self.assertIn('私密原话', row['transcript'])
            self.assertIsNone(row['scrubbed_at'])
            db.execute('DROP TRIGGER fail_scrub')
        self.assertTrue(self.revisions.scrub_project_data(project['id']))
        with self.revisions.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM project_cleanup_associations WHERE project_id=?', (project['id'],)).fetchone()[0], 1)

    def test_process_exit_between_association_and_scrub_rolls_back(self):
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '私密原话'}], [], 45000, '')
        self.revisions.begin_deletion(project['id'])
        script = '''
import os, sqlite3, sys
from contextlib import contextmanager
from local_revisions import LocalRevisions
class CrashConnection(sqlite3.Connection):
    def execute(self, sql, *args, **kwargs):
        if sql.startswith('UPDATE projects SET scrubbed_at='):
            os._exit(73)
        return super().execute(sql, *args, **kwargs)
revision = LocalRevisions(sys.argv[1])
@contextmanager
def connect():
    db = sqlite3.connect(sys.argv[1], timeout=10, factory=CrashConnection)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    try:
        with db:
            yield db
    finally:
        db.close()
revision.connect = connect
revision.scrub_project_data(sys.argv[2])
'''
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'apps/api')}
        result = subprocess.run([sys.executable, '-c', script, str(self.projects_db), project['id']],
                                cwd=ROOT, env=env, timeout=15)
        self.assertEqual(result.returncode, 73)
        with self.revisions.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM project_cleanup_associations WHERE project_id=?', (project['id'],)).fetchone()[0], 0)
            row = db.execute('SELECT transcript,scrubbed_at FROM projects WHERE id=?', (project['id'],)).fetchone()
            self.assertIn('私密原话', row['transcript'])
            self.assertIsNone(row['scrubbed_at'])
        self.assertTrue(self.revisions.scrub_project_data(project['id']))

    def test_corrupt_association_cannot_establish_clearance(self):
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        self.revisions.begin_deletion(project['id'])
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        with self.revisions.connect() as db:
            db.execute('PRAGMA ignore_check_constraints=ON')
            db.execute("UPDATE project_cleanup_associations SET has_upload=1, upload_id='bad' WHERE project_id=?", (project['id'],))
        report = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db, self.uploads_db,
                                              artifacts=self.artifacts)
        self.assertEqual(report['association']['status'], 'invalid')
        self.assertIn('cleanup_association_invalid', report['unverifiedChecks'])
        self.assertIsNone(report['knownDataCleared'])

    def test_upload_analysis_and_wrong_upload_are_reported_conservatively(self):
        data = b'shared source'
        upload = self.uploads.create(len(data), __import__('hashlib').sha256(data).hexdigest())
        self.uploads.append(upload, 0, data)
        self.uploads.finish(upload)
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}]
        project = self.revisions.create(sentences, [], 45000, '', upload_id=upload)
        self.revisions.create(sentences, [], 45000, '', upload_id=upload)
        analysis = self.jobs.create('analyze', {'uploadId': upload})
        claim = self.jobs.claim(kind='analyze')
        self.assertEqual(claim['id'], analysis)
        work = self.artifacts / f'.cf-a-{analysis}-{claim["token"]}-abcdefgh'
        work.mkdir()
        (work / 'speech.wav').write_bytes(b'private')
        report = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db,
                                              self.uploads_db, upload, self.artifacts)
        self.assertFalse(report['knownDataCleared'])
        self.assertEqual(report['jobs']['uploadJobCount'], 1)
        self.assertEqual(report['jobs']['artifacts'], [work.name])
        self.assertEqual(report['upload']['activeProjectReferences'], 2)
        self.assertIn('upload_has_active_project_references', report['unverifiedChecks'])
        wrong = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db,
                                             self.uploads_db, 'f' * 32, self.artifacts)
        self.assertIn('upload_id_does_not_match_project', wrong['unverifiedChecks'])
        self.assertFalse(wrong['verificationComplete'])

    def test_verification_connection_is_read_only(self):
        db = storage_admin._open_readonly(self.projects_db)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute('CREATE TABLE should_not_exist (value TEXT)')
        finally:
            db.close()

    def test_unattributable_jobs_and_orphan_relations_are_not_silently_ignored(self):
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        self.revisions.begin_deletion(project['id'])
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        ambiguous = self.jobs.create('preview', {})
        malformed = self.jobs.create('analyze', {'uploadId': 'd' * 32})
        (self.artifacts / f'{ambiguous}-{"a" * 32}.mp4').write_bytes(b'unknown owner')
        with self.jobs.connect() as db:
            db.execute('UPDATE jobs SET payload=? WHERE id=?', ('not-json', malformed))
            db.execute('INSERT INTO job_requests(request_key,request_hash,job_id) VALUES (?,?,?)',
                       ('orphan-request', 'hash', 'b' * 32))
        report = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db,
                                              self.uploads_db, 'c' * 32, self.artifacts)
        self.assertEqual(report['jobs']['unattributableJobCount'], 2)
        self.assertEqual(report['jobs']['orphanRelationCount'], 1)
        self.assertIn('unattributable_job_metadata', report['unverifiedChecks'])
        self.assertIn('orphan_job_relations', report['unverifiedChecks'])
        self.assertIsNone(report['knownDataCleared'])

    def test_scrubbed_row_with_remaining_keyword_and_intent_is_residual(self):
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        self.revisions.begin_deletion(project['id'])
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        with self.revisions.connect() as db:
            db.execute('UPDATE projects SET keyword=?, intent_id=?, duration_ms=? WHERE id=?',
                       ('敏感词', 'private-intent', 45000, project['id']))
        report = storage_admin.verify_project(self.projects_db, project['id'])
        self.assertIn('project_data', report['knownResiduals'])
        self.assertFalse(report['knownDataCleared'])
        self.assertTrue(report['project']['hasKeyword'])
        self.assertTrue(report['project']['hasIntentId'])
        self.assertTrue(report['project']['hasDuration'])
        self.assertNotIn('敏感词', str(report))
        self.assertNotIn('private-intent', str(report))

    def test_malformed_empty_transcript_or_cues_are_not_treated_as_scrubbed(self):
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        self.revisions.begin_deletion(project['id'])
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        for value in ('{}', 'null', 'false', '0', '""', 'broken', ''):
            with self.subTest(value=value):
                with self.revisions.connect() as db:
                    db.execute('UPDATE projects SET transcript=?, cues=? WHERE id=?', (value, value, project['id']))
                report = storage_admin.verify_project(self.projects_db, project['id'])
                self.assertTrue(report['project']['hasTranscript'])
                self.assertTrue(report['project']['hasCues'])
                self.assertIn('project_data', report['knownResiduals'])
                self.assertFalse(report['knownDataCleared'])

    def test_broken_upload_symlink_is_still_a_residual(self):
        upload = 'a' * 32
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '', upload_id=upload)
        expected = self.uploads_db.parent / f'{upload}.bin'
        original = Path.lstat
        def fake_lstat(path):
            if path == expected:
                return object()
            return original(path)
        with patch.object(Path, 'lstat', fake_lstat):
            report = storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db,
                                                  self.uploads_db, upload, self.artifacts)
        self.assertTrue(report['upload']['fileExists'])
        self.assertIn('upload_data', report['knownResiduals'])

    def test_upload_metadata_access_error_does_not_report_clear(self):
        upload = 'a' * 32
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '', upload_id=upload)
        expected = self.uploads_db.parent / f'{upload}.bin'
        original = Path.lstat
        def denied(path):
            if path == expected:
                raise PermissionError('denied')
            return original(path)
        with patch.object(Path, 'lstat', denied), self.assertRaises(PermissionError):
            storage_admin.verify_project(self.projects_db, project['id'], self.jobs_db,
                                         self.uploads_db, upload, self.artifacts)

    def test_sidecar_metadata_access_error_does_not_report_clear(self):
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        sidecar = Path(str(self.projects_db) + '-wal')
        original = Path.lstat
        def denied(path):
            if path == sidecar:
                raise PermissionError('denied')
            return original(path)
        with patch.object(Path, 'lstat', denied), self.assertRaises(PermissionError):
            storage_admin.verify_project(self.projects_db, project['id'])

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
