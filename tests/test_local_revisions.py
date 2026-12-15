import importlib.util
import tempfile
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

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

    def test_changed_intent_invalidates_old_writer(self):
        new_intent = self.store.change_intent(self.project['id'], self.project['intentId'], '晴天')
        with self.assertRaisesRegex(module.Conflict, 'INTENT_CONFLICT'):
            self.store.save(self.project['id'], self.project['intentId'], 0, 's1', 's1', [], 'contain')
        with self.assertRaisesRegex(ValueError, '必含词'):
            self.store.save(self.project['id'], new_intent, 0, 's1', 's1', [], 'contain')
        self.assertIsNone(self.store.get(self.project['id'], 1))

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
        restored = module.LocalRevisions(path).get_project('old')
        self.assertEqual((restored['topic'], restored['targetSec'], restored['requiredKeyword']), ('', 45, '阴天'))
