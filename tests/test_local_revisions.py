import importlib.util
import tempfile
import sqlite3
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'apps/api'))

spec = importlib.util.spec_from_file_location('local_revisions', Path(__file__).resolve().parents[1] / 'apps/api/local_revisions.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class LocalRevisionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = module.LocalRevisions(Path(self.tmp.name) / 'revisions.sqlite')
        self.project = self.store.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天'}],
                                         [{'id': 'c1', 'startMs': 0, 'endMs': 1000, 'text': '阴天'}], 45000, '阴天')

    def test_concurrent_saves_only_one_succeeds(self):
        def save():
            try:
                return self.store.save(self.project['id'], self.project['intentId'], 0, 's1', 's1', [], 'contain')
            except module.Conflict as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: save(), range(2)))
        self.assertEqual(sum(isinstance(r, dict) for r in results), 1)
        self.assertIn('REVISION_CONFLICT', results)
        self.assertEqual(self.store.get(self.project['id'], 1)['edit']['source']['outMs'], 45000)

    def test_creation_and_idempotent_replay_include_actual_expiry(self):
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天'}]
        created = self.store.create(sentences, [], 45000, '阴天', request_key='expiry-create')
        repeated = self.store.create(sentences, [], 45000, '阴天', request_key='expiry-create')
        self.assertEqual(created, repeated)
        self.assertIsInstance(created['expiresAt'], int)
        self.assertEqual(created['expiresAt'], self.store.get_project(created['id'])['expiresAt'])

    def test_request_outcome_does_not_treat_uncommitted_mapping_as_complete(self):
        project_id = self.project['id']
        with closing(sqlite3.connect(self.store.database, timeout=10)) as writer:
            writer.execute('BEGIN IMMEDIATE')
            writer.execute('INSERT INTO project_requests VALUES (?,?,?,?)',
                           ('in-flight', 'hash', project_id, self.project['intentId']))
            self.assertIsNone(self.store.request_outcome('create', 'in-flight', None))
            writer.commit()
        self.assertEqual(self.store.request_outcome('create', 'in-flight', None), {'projectId': project_id})

    def test_request_outcome_does_not_claim_success_for_corrupt_revision(self):
        project = self.project
        self.store.save(project['id'], project['intentId'], 0, 's1', 's1', [], 'contain', request_key='saved')
        self.assertEqual(self.store.request_outcome('save', 'saved', project['id'])['revision'], 1)
        with self.store.connect() as db:
            db.execute('UPDATE revisions SET document=? WHERE project_id=? AND revision=1', ('{bad', project['id']))
        self.assertIsNone(self.store.request_outcome('save', 'saved', project['id']))
        with self.store.connect() as db:
            db.execute('UPDATE revisions SET document=? WHERE project_id=? AND revision=1',
                       ('{"revision":true,"intentId":"' + project['intentId'] + '"}', project['id']))
        self.assertIsNone(self.store.request_outcome('save', 'saved', project['id']))

    def test_changed_intent_invalidates_old_writer(self):
        new_intent = self.store.change_intent(self.project['id'], self.project['intentId'], '晴天')
        with self.assertRaisesRegex(module.Conflict, 'INTENT_CONFLICT'):
            self.store.save(self.project['id'], self.project['intentId'], 0, 's1', 's1', [], 'contain')
        with self.assertRaisesRegex(ValueError, '必含词'):
            self.store.save(self.project['id'], new_intent, 0, 's1', 's1', [], 'contain')
        self.assertIsNone(self.store.get(self.project['id'], 1))

    def test_intent_change_is_idempotent_and_old_revision_is_not_current(self):
        p = self.project
        self.store.save(p['id'], p['intentId'], 0, 's1', 's1', [], 'contain')
        intent = self.store.change_intent(p['id'], p['intentId'], '晴天', '新主题', 30, 'intent-key')
        self.assertEqual(self.store.change_intent(p['id'], p['intentId'], '晴天', '新主题', 30, 'intent-key'), intent)
        with self.assertRaisesRegex(module.Conflict, 'IDEMPOTENCY_CONFLICT'):
            self.store.change_intent(p['id'], p['intentId'], '', '新主题', 30, 'intent-key')
        restored = self.store.get_project(p['id'])
        self.assertEqual((restored['intentId'], restored['topic'], restored['targetSec'], restored['requiredKeyword']),
                         (intent, '新主题', 30, '晴天'))
        self.assertFalse(restored['hasCurrentRevision'])
        self.assertIsNone(restored['latestRevision'])
        with self.assertRaisesRegex(module.Conflict, 'INTENT_CONFLICT'):
            self.store.save(p['id'], p['intentId'], 1, 's1', 's1', [], 'contain')
        with self.assertRaisesRegex(ValueError, '必含词'):
            self.store.save(p['id'], intent, 1, 's1', 's1', [], 'contain')
        corrected = self.store.change_intent(p['id'], intent, '阴天', '新主题', 30, 'correct-intent')
        new_revision = self.store.save(p['id'], corrected, 1, 's1', 's1', [], 'contain')
        self.assertEqual(new_revision['revision'], 2)
        self.assertTrue(self.store.get_project(p['id'])['hasCurrentRevision'])

    def test_concurrent_intent_changes_only_one_succeeds(self):
        p = self.project
        def change(topic):
            try:
                return self.store.change_intent(p['id'], p['intentId'], '', topic, 45, topic)
            except module.Conflict as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(change, ['主题甲', '主题乙']))
        self.assertEqual(results.count('INTENT_CONFLICT'), 1)

    def test_restore_creates_new_version_with_same_edit_and_idempotency(self):
        p = self.project
        first = self.store.save(p['id'], p['intentId'], 0, 's1', 's1', [{'cueId': 'c1', 'text': '侧光'}], 'contain')
        self.store.save(p['id'], p['intentId'], 1, 's1', 's1', [], 'cover')
        restored = self.store.restore(p['id'], p['intentId'], 2, 1, request_key='restore')
        self.assertEqual(restored['revision'], 3)
        self.assertEqual(restored['parentRevision'], 2)
        self.assertEqual(restored['restoredFromRevision'], 1)
        self.assertEqual(restored['edit'], first['edit'])
        self.assertEqual(self.store.restore(p['id'], p['intentId'], 2, 1, request_key='restore'), restored)
        with self.assertRaisesRegex(module.Conflict, 'IDEMPOTENCY_CONFLICT'):
            self.store.restore(p['id'], p['intentId'], 2, 2, request_key='restore')
        history = self.store.list_revisions(p['id'], limit=2)
        self.assertEqual([r['revision'] for r in history['revisions']], [3, 2])
        self.assertTrue(history['hasMore'])
        self.assertEqual(history['revisions'][0]['restoredFromRevision'], 1)

    def test_historical_revision_documents_are_immutable_for_comparison(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'workers/media'))
        from revision_render import revision_srt
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 25000, 'text': '实验一'},
                     {'id': 's2', 'startMs': 25000, 'endMs': 50000, 'text': '实验二'},
                     {'id': 's3', 'startMs': 50000, 'endMs': 75000, 'text': '实验三'}]
        proj = self.store.create(sentences, sentences, 75000, '', topic='对比')
        p = proj
        self.store.save(p['id'], p['intentId'], 0, 's1', 's2', [{'cueId': 's1', 'text': 'v1 字幕'}], 'contain')
        self.store.save(p['id'], p['intentId'], 1, 's2', 's3', [], 'cover', style='bold')
        snap1 = self.store.get(p['id'], 1)
        self.assertEqual(snap1['revision'], 1)
        self.assertEqual(self.store.get(p['id'], 2)['edit']['captions'][0]['text'], '实验二')
        srt1 = revision_srt(snap1)
        self.assertIn('v1 字幕', srt1)
        self.assertIn('实验二', srt1)
        self.assertNotIn('实验三', srt1)
        self.assertNotIn('v1 字幕', revision_srt(self.store.get(p['id'], 2)))
        self.assertEqual([row['revision'] for row in self.store.list_revisions(p['id'])['revisions']], [2, 1])

    def test_restore_rejects_old_intent_and_stale_concurrent_writer(self):
        p = self.project
        self.store.save(p['id'], p['intentId'], 0, 's1', 's1', [], 'contain')
        def restore(key):
            try:
                return self.store.restore(p['id'], p['intentId'], 1, 1, request_key=key)
            except module.Conflict as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(restore, ['first', 'second']))
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        self.assertIn('REVISION_CONFLICT', results)
        intent = self.store.change_intent(p['id'], p['intentId'], '')
        self.assertFalse(self.store.list_revisions(p['id'])['revisions'][0]['restorable'])
        with self.assertRaisesRegex(module.Conflict, 'INTENT_CONFLICT'):
            self.store.restore(p['id'], intent, 2, 1, request_key='old-intent')

    def test_retry_returns_same_revision_and_different_payload_conflicts(self):
        args = (self.project['id'], self.project['intentId'], 0, 's1', 's1', [], 'contain')
        first = self.store.save(*args, request_key='retry-1')
        self.assertEqual(self.store.save(*args, request_key='retry-1'), first)
        with self.assertRaisesRegex(module.Conflict, 'IDEMPOTENCY_CONFLICT'):
            self.store.save(*args[:-1], 'cover', request_key='retry-1')
        self.store.change_intent(self.project['id'], self.project['intentId'], '')
        with self.assertRaisesRegex(module.Conflict, 'INTENT_CONFLICT'):
            self.store.save(*args, request_key='retry-1')
        self.assertIsNone(self.store.get(self.project['id'], 2))

    def test_concurrent_same_key_reuses_committed_revision(self):
        def save():
            return self.store.save(self.project['id'], self.project['intentId'], 0, 's1', 's1', [], 'contain', 'same-key')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: save(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertIsNone(self.store.get(self.project['id'], 2))

    def test_legacy_project_migrates_without_losing_data(self):
        path = Path(self.tmp.name) / 'legacy.sqlite'
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE projects (id TEXT PRIMARY KEY, intent_id TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0, transcript TEXT NOT NULL, cues TEXT NOT NULL, duration_ms INTEGER NOT NULL, keyword TEXT NOT NULL)')
            db.execute("INSERT INTO projects VALUES ('old', 'intent', 0, '[]', '[]', 45000, '阴天')")
        db.close()
        legacy = module.LocalRevisions(path)
        restored = legacy.get_project('old')
        self.assertEqual((restored['topic'], restored['targetSec'], restored['requiredKeyword']), ('', 45, '阴天'))
        self.assertIsNone(legacy.list_projects()['projects'][0]['updatedAt'])

    def test_project_list_paginates_and_excludes_transcript(self):
        another = self.store.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '隐私原文'}],
                                    [], 45000, '', topic='第二个项目')
        with self.store.connect() as db:
            db.execute('UPDATE projects SET updated_at=10 WHERE id=?', (self.project['id'],))
            db.execute('UPDATE projects SET updated_at=20 WHERE id=?', (another['id'],))
        page = self.store.list_projects(limit=1)
        self.assertTrue(page['hasMore'])
        self.assertEqual(page['projects'][0]['id'], another['id'])
        self.assertNotIn('隐私原文', str(page))
        self.assertEqual(self.store.list_projects(limit=1, offset=1)['projects'][0]['id'], self.project['id'])
        self.assertFalse(self.store.list_projects(limit=1, offset=1)['hasMore'])
        self.store.save(self.project['id'], self.project['intentId'], 0, 's1', 's1', [], 'contain')
        self.assertEqual(self.store.list_projects(limit=1)['projects'][0]['id'], self.project['id'])

    def test_deletion_fences_project_reads_writes_and_idempotent_retries(self):
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天'}]
        p = self.store.create(sentences, [], 45000, '', request_key='create-key', upload_id='upload')
        revision = self.store.save(p['id'], p['intentId'], 0, 's1', 's1', [], 'contain', request_key='save-key')
        self.assertTrue(self.store.begin_deletion(p['id']))
        self.assertTrue(self.store.begin_deletion(p['id']))
        self.assertIsNone(self.store.get_project(p['id']))
        self.assertIsNone(self.store.get(p['id'], revision['revision']))
        self.assertIsNone(self.store.list_revisions(p['id']))
        self.assertNotIn(p['id'], [item['id'] for item in self.store.list_projects()['projects']])
        with self.assertRaisesRegex(module.Conflict, 'PROJECT_UNAVAILABLE'):
            self.store.create(sentences, [], 45000, '', request_key='create-key', upload_id='upload')
        with self.assertRaisesRegex(module.Conflict, 'PROJECT_UNAVAILABLE'):
            self.store.save(p['id'], p['intentId'], 0, 's1', 's1', [], 'contain', request_key='save-key')
        with self.assertRaisesRegex(module.Conflict, 'PROJECT_UNAVAILABLE'):
            self.store.change_intent(p['id'], p['intentId'], '', request_key='intent-key')
        with self.assertRaisesRegex(module.Conflict, 'PROJECT_UNAVAILABLE'):
            self.store.with_current_revision(p['id'], p['intentId'], 1, lambda *_: self.fail('callback invoked'))
        pending = self.store.pending_deletions()
        self.assertEqual([(item['id'], item['uploadId']) for item in pending], [(p['id'], 'upload')])
        self.assertIsNotNone(pending[0]['deletingAt'])
        self.assertEqual(module.LocalRevisions(self.store.database).pending_deletions(), pending)

    def test_expiry_is_recorded_and_transition_rechecks_deadline(self):
        p = self.project
        with self.store.connect() as db:
            row = db.execute('SELECT created_at, expires_at FROM projects WHERE id=?', (p['id'],)).fetchone()
        self.assertEqual(row['expires_at'] - row['created_at'], module.PROJECT_TTL_SECONDS)
        self.assertNotIn(p['id'], self.store.expired_project_ids())
        self.assertFalse(self.store.begin_deletion(p['id'], only_if_expired=True))
        with self.store.connect() as db:
            db.execute('UPDATE projects SET expires_at=unixepoch()-1 WHERE id=?', (p['id'],))
        self.assertIn(p['id'], self.store.expired_project_ids())
        self.assertTrue(self.store.begin_deletion(p['id'], only_if_expired=True))
        self.assertNotIn(p['id'], self.store.expired_project_ids())
        self.assertFalse(self.store.begin_deletion('not-found'))

    def test_deletion_serializes_with_task_creation(self):
        p = self.store.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天'}], [], 45000, '', upload_id='upload')
        self.store.save(p['id'], p['intentId'], 0, 's1', 's1', [], 'contain')
        inside, release, deleted = threading.Event(), threading.Event(), threading.Event()
        def create_task():
            def callback(*args):
                inside.set()
                if not release.wait(5):
                    raise TimeoutError('test did not release callback')
                return 'task-created'
            return self.store.with_current_revision(p['id'], p['intentId'], 1, callback)
        def delete():
            result = self.store.begin_deletion(p['id'])
            deleted.set()
            return result
        with ThreadPoolExecutor(max_workers=2) as pool:
            task = pool.submit(create_task)
            self.assertTrue(inside.wait(5))
            deletion = pool.submit(delete)
            try:
                self.assertFalse(deleted.wait(0.1))
            finally:
                release.set()
            self.assertEqual(task.result(timeout=5), 'task-created')
            self.assertTrue(deletion.result(timeout=5))
        with self.assertRaisesRegex(module.Conflict, 'PROJECT_UNAVAILABLE'):
            self.store.with_current_revision(p['id'], p['intentId'], 1, lambda *_: self.fail('callback invoked'))

    def test_last_reference_retirement_serializes_with_analysis_creation(self):
        p = self.store.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天'}], [], 45000, '', upload_id='upload')
        inside, release, deleted = threading.Event(), threading.Event(), threading.Event()
        def analysis():
            def callback():
                inside.set()
                if not release.wait(5):
                    raise TimeoutError('test did not release callback')
                return 'analysis-created'
            return self.store.with_available_upload('upload', callback)
        def delete():
            result = self.store.begin_deletion(p['id'])
            deleted.set()
            return result
        with ThreadPoolExecutor(max_workers=2) as pool:
            task = pool.submit(analysis)
            self.assertTrue(inside.wait(5))
            deletion = pool.submit(delete)
            try:
                self.assertFalse(deleted.wait(0.1))
            finally:
                release.set()
            self.assertEqual(task.result(timeout=5), 'analysis-created')
            self.assertTrue(deletion.result(timeout=5))
        self.assertTrue(self.store.upload_retiring('upload'))
        with self.assertRaisesRegex(module.Conflict, 'UPLOAD_UNAVAILABLE'):
            self.store.with_available_upload('upload', lambda: self.fail('callback invoked'))
        with self.assertRaisesRegex(module.Conflict, 'UPLOAD_UNAVAILABLE'):
            self.store.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天'}], [], 45000, '', upload_id='upload')

    def test_upload_retirement_waits_for_reference_lock_across_processes(self):
        project = self.store.create([{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天'}],
                                    [], 45000, '', upload_id='upload')
        code = """import sys
from pathlib import Path
from apps.api.local_revisions import LocalRevisions
store = LocalRevisions(Path(sys.argv[1]))
print('READY', flush=True)
sys.stdin.readline()
print('STARTED', flush=True)
print('DELETED' if store.begin_deletion(sys.argv[2]) else 'FAILED', flush=True)
"""
        child = subprocess.Popen([sys.executable, '-u', '-c', code, str(self.store.database), project['id']],
                                 cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'READY')
            def create_reference():
                child.stdin.write('go\n')
                child.stdin.flush()
                self.assertEqual(child.stdout.readline().strip(), 'STARTED')
                with self.assertRaises(subprocess.TimeoutExpired):
                    child.wait(timeout=0.25)
                return 'committed'
            self.assertEqual(self.store.with_available_upload('upload', create_reference), 'committed')
            stdout, stderr = child.communicate(timeout=10)
            self.assertEqual(child.returncode, 0, stderr)
            self.assertEqual(stdout.strip(), 'DELETED')
            self.assertTrue(self.store.upload_retiring('upload'))
            with self.assertRaisesRegex(module.Conflict, 'UPLOAD_UNAVAILABLE'):
                self.store.with_available_upload('upload', lambda: self.fail('callback invoked'))
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)

    def test_expiry_fences_access_before_background_scan_and_preserves_shared_upload(self):
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天'}]
        p1 = self.store.create(sentences, [], 45000, '', upload_id='asset')
        p2 = self.store.create(sentences, [], 45000, '', upload_id='asset')
        self.store.save(p1['id'], p1['intentId'], 0, 's1', 's1', [], 'contain')
        with self.store.connect() as db:
            db.execute('UPDATE projects SET expires_at=unixepoch()-1 WHERE id=?', (p1['id'],))
        self.assertFalse(self.store.project_active(p1['id']))
        self.assertIsNone(self.store.get_project(p1['id']))
        self.assertIsNone(self.store.get(p1['id'], 1))
        self.assertFalse(self.store.upload_retiring('asset'))
        with self.assertRaisesRegex(module.Conflict, 'PROJECT_UNAVAILABLE'):
            self.store.with_current_revision(p1['id'], p1['intentId'], 1, lambda *_: self.fail('callback invoked'))
        self.assertEqual(self.store.expire_due(), 1)
        self.assertFalse(self.store.upload_retiring('asset'))
        with self.store.connect() as db:
            db.execute('UPDATE projects SET expires_at=unixepoch()-1 WHERE id=?', (p2['id'],))
        self.assertTrue(self.store.upload_retiring('asset'))
        with self.assertRaisesRegex(module.Conflict, 'UPLOAD_UNAVAILABLE'):
            self.store.with_available_upload('asset', lambda: self.fail('callback invoked'))
        with self.assertRaisesRegex(module.Conflict, 'UPLOAD_UNAVAILABLE'):
            self.store.create(sentences, [], 45000, '', upload_id='asset')
        self.assertEqual(self.store.expire_due(), 1)
        self.assertEqual(self.store.expire_due(), 0)
        self.assertEqual(self.store.retired_upload_status('asset'), 'PENDING')

    def test_existing_projects_are_not_silently_enrolled_on_upgrade(self):
        path = Path(self.tmp.name) / 'pre-expiry.sqlite'
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE projects (id TEXT PRIMARY KEY, intent_id TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0, '
                       'transcript TEXT NOT NULL, cues TEXT NOT NULL, duration_ms INTEGER NOT NULL, keyword TEXT NOT NULL, '
                       'created_at INTEGER, expires_at INTEGER)')
            db.execute("INSERT INTO projects VALUES ('old', 'intent', 0, '[]', '[]', 45000, '', 1, 2)")
        db.close()
        migrated = module.LocalRevisions(path)
        self.assertEqual(migrated.expire_due(), 0)
        self.assertTrue(migrated.project_active('old'))
        self.assertIsNone(migrated.get_project('old')['expiresAt'])
        self.assertFalse(migrated.begin_deletion('old', only_if_expired=True))
