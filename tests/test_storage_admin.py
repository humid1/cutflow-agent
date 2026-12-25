import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/api'))
sys.path.insert(0, str(ROOT / 'workers/media'))
from local_jobs import LocalJobs
from local_revisions import LocalRevisions
from local_uploads import LocalUploads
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
        self.assertIsNone(report['knownDataCleared'], report)
        self.assertTrue(report['checkedDataClear'])
        self.assertFalse(report['verificationComplete'])
        self.assertIn('original_upload_association_unknown', report['unverifiedChecks'])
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

    def test_incomplete_checks_unknown_projects_and_orphan_artifacts_never_report_cleared(self):
        project = self.revisions.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '原话'}], [], 45000, '')
        self.revisions.begin_deletion(project['id'])
        local_worker.cleanup_once(self.uploads, self.jobs, self.artifacts, self.revisions)
        partial = storage_admin.verify_project(self.projects_db, project['id'])
        self.assertIsNone(partial['knownDataCleared'])
        self.assertIn('jobs_db_not_provided', partial['unverifiedChecks'])
        self.assertIn('uploads_db_not_provided', partial['unverifiedChecks'])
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
