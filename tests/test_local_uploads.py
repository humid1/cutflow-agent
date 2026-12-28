import hashlib
import importlib.util
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('local_uploads', Path(__file__).resolve().parents[1] / 'apps/api/local_uploads.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class LocalUploadsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = module.LocalUploads(Path(self.tmp.name))
        self.data = b'hello video'
        self.upload = self.store.create(len(self.data), hashlib.sha256(self.data).hexdigest())

    def test_resume_verify_and_freeze(self):
        self.assertEqual(self.store.append(self.upload, 0, self.data[:5]), 5)
        reopened = module.LocalUploads(Path(self.tmp.name))
        self.assertEqual(reopened.status(self.upload)['offset'], 5)
        self.assertEqual(reopened.status(self.upload)['sha256'], hashlib.sha256(self.data).hexdigest())
        with self.assertRaisesRegex(module.UploadError, 'OFFSET_CONFLICT'):
            reopened.append(self.upload, 0, b'wrong')
        reopened.append(self.upload, 5, self.data[5:])
        self.assertEqual(reopened.finish(self.upload).read_bytes(), self.data)
        with self.assertRaisesRegex(module.UploadError, 'UPLOAD_CLOSED'):
            reopened.append(self.upload, len(self.data), b'x')

    def test_recovers_uncommitted_trailing_bytes(self):
        self.store.append(self.upload, 0, self.data[:5])
        with self.store._path(self.upload).open('ab') as file:
            file.write(b'crash residue')
        self.store.append(self.upload, 5, self.data[5:])
        self.assertEqual(self.store.finish(self.upload).read_bytes(), self.data)

    def test_prefix_evidence_merges_safely_and_is_removed_on_finish(self):
        self.store.append(self.upload, 0, self.data[:3])
        self.store.append(self.upload, 3, self.data[3:5])
        with self.store.connect() as db:
            segments = db.execute('SELECT start_offset, end_offset, sha256 FROM upload_integrity_segments WHERE upload_id=?',
                                  (self.upload,)).fetchall()
        self.assertEqual(len(segments), 1)
        self.assertEqual((segments[0]['start_offset'], segments[0]['end_offset'], segments[0]['sha256']),
                         (0, 5, hashlib.sha256(self.data[:5]).hexdigest()))
        path = self.store._path(self.upload)
        path.write_bytes(b'X' + self.data[1:5])
        with self.assertRaisesRegex(module.UploadError, 'PREFIX_CORRUPT'):
            self.store.append(self.upload, 5, self.data[5:])
        self.assertEqual(self.store.status(self.upload)['offset'], 5)
        self.assertEqual(path.read_bytes(), b'X' + self.data[1:5])
        path.write_bytes(self.data[:5])
        self.store.append(self.upload, 5, self.data[5:])
        self.store.finish(self.upload)
        with self.store.connect() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM upload_integrity WHERE upload_id=?', (self.upload,)).fetchone())
            self.assertIsNone(db.execute('SELECT 1 FROM upload_integrity_segments WHERE upload_id=?', (self.upload,)).fetchone())

    def test_missing_integrity_metadata_never_silently_rebaselines(self):
        self.store.append(self.upload, 0, self.data[:5])
        with self.store.connect() as db:
            db.execute('DELETE FROM upload_integrity WHERE upload_id=?', (self.upload,))
        reopened = module.LocalUploads(Path(self.tmp.name))
        with self.assertRaisesRegex(module.UploadError, 'INTEGRITY_STATE_INVALID'):
            reopened.append(self.upload, 5, self.data[5:])
        self.assertEqual(reopened.status(self.upload)['offset'], 5)

    def test_missing_and_truncated_files_are_not_recreated_or_modified(self):
        self.store.append(self.upload, 0, self.data[:5])
        path = self.store._path(self.upload)
        path.unlink()
        with self.assertRaisesRegex(module.UploadError, 'DATA_MISSING'):
            self.store.append(self.upload, 5, self.data[5:])
        self.assertFalse(path.exists())
        self.assertEqual(self.store.status(self.upload)['offset'], 5)
        path.write_bytes(self.data[:3])
        with self.assertRaisesRegex(module.UploadError, 'DATA_MISSING'):
            self.store.append(self.upload, 5, self.data[5:])
        self.assertEqual(path.read_bytes(), self.data[:3])
        self.assertEqual(self.store.status(self.upload)['offset'], 5)

    def test_corrupt_large_last_segment_is_checked_before_a_large_append(self):
        data = b'a' * 80000 + b'b' * 80000
        upload = self.store.create(len(data), hashlib.sha256(data).hexdigest())
        self.store.append(upload, 0, data[:80000])
        path = self.store._path(upload)
        path.write_bytes(b'X' + data[1:80000])
        with self.assertRaisesRegex(module.UploadError, 'PREFIX_CORRUPT'):
            self.store.append(upload, 80000, data[80000:])
        self.assertEqual(self.store.status(upload)['offset'], 80000)

    def test_digest_mismatch_and_concurrent_offset(self):
        def append():
            try:
                return self.store.append(self.upload, 0, b'xxxxx')
            except module.UploadError as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: append(), range(2)))
        self.assertCountEqual(results, [5, 'OFFSET_CONFLICT'])
        self.store.append(self.upload, 5, self.data[5:])
        with self.assertRaisesRegex(module.UploadError, 'DIGEST_MISMATCH'):
            self.store.finish(self.upload)
        self.assertEqual(self.store.status(self.upload)['state'], 'OPEN')

    def test_expired_upload_cleanup_and_completed_file_preservation(self):
        self.store.append(self.upload, 0, self.data[:5])
        complete = self.store.create(len(self.data), hashlib.sha256(self.data).hexdigest())
        self.store.append(complete, 0, self.data)
        completed_path = self.store.finish(complete)
        with self.store.connect() as db:
            db.execute('UPDATE uploads SET expires_at=unixepoch()-1')
        for method in (lambda: self.store.status(self.upload),
                       lambda: self.store.append(self.upload, 5, self.data[5:]),
                       lambda: self.store.finish(self.upload)):
            with self.assertRaisesRegex(module.UploadError, 'EXPIRED'):
                method()
        self.assertEqual(self.store.cleanup_expired(), 1)
        self.assertEqual(self.store.cleanup_expired(), 0)
        with self.store.connect() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM upload_integrity WHERE upload_id=?', (self.upload,)).fetchone())
            self.assertIsNone(db.execute('SELECT 1 FROM upload_integrity_segments WHERE upload_id=?', (self.upload,)).fetchone())
        self.assertEqual(completed_path.read_bytes(), self.data)
        self.assertEqual(self.store.status(complete)['state'], 'COMPLETE')

    def test_locked_expired_upload_does_not_block_others_and_retries(self):
        self.store.append(self.upload, 0, self.data[:5])
        second = self.store.create(len(self.data), hashlib.sha256(self.data).hexdigest(), 'other')
        self.store.append(second, 0, self.data[:5])
        first_path, second_path = self.store._path(self.upload), self.store._path(second)
        with self.store.connect() as db:
            db.execute('UPDATE uploads SET expires_at=unixepoch()-1')
        path_type = type(first_path)
        original = path_type.unlink
        def unlink(path, *args, **kwargs):
            if path == first_path:
                raise PermissionError('file locked')
            return original(path, *args, **kwargs)
        with patch.object(path_type, 'unlink', unlink), self.assertLogs(level='WARNING') as logs:
            self.assertEqual(self.store.cleanup_expired(), 1)
        self.assertNotIn(str(first_path), str(logs.output))
        self.assertTrue(first_path.exists())
        self.assertFalse(second_path.exists())
        with self.store.connect() as db:
            self.assertIsNotNone(db.execute('SELECT 1 FROM uploads WHERE id=?', (self.upload,)).fetchone())
            self.assertIsNone(db.execute('SELECT 1 FROM uploads WHERE id=?', (second,)).fetchone())
        self.assertEqual(self.store.cleanup_expired(), 1)
        self.assertFalse(first_path.exists())

    def test_invalid_expired_identifier_does_not_block_valid_sessions(self):
        self.store.append(self.upload, 0, self.data[:5])
        with self.store.connect() as db:
            db.execute('UPDATE uploads SET expires_at=unixepoch()-1')
            db.execute("INSERT INTO uploads (id, size, digest, expires_at) VALUES ('bad-id', 1, ?, unixepoch()-1)",
                       (hashlib.sha256(b'x').hexdigest(),))
        with self.assertLogs(level='WARNING'):
            self.assertEqual(self.store.cleanup_expired(), 1)
        with self.store.connect() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM uploads WHERE id='bad-id'").fetchone())
            self.assertIsNone(db.execute('SELECT 1 FROM uploads WHERE id=?', (self.upload,)).fetchone())

    def test_concurrent_cleanup_counts_each_expired_session_once(self):
        self.store.append(self.upload, 0, self.data[:5])
        with self.store.connect() as db:
            db.execute('UPDATE uploads SET expires_at=unixepoch()-1')
        other = module.LocalUploads(Path(self.tmp.name))
        with ThreadPoolExecutor(max_workers=2) as pool:
            counts = list(pool.map(lambda store: store.cleanup_expired(), (self.store, other)))
        self.assertEqual(sum(counts), 1)
        self.assertFalse(self.store._path(self.upload).exists())

    def test_discard_failed_upload_then_start_again(self):
        self.store.append(self.upload, 0, b'x' * len(self.data))
        with self.assertRaisesRegex(module.UploadError, 'DIGEST_MISMATCH'):
            self.store.finish(self.upload)
        self.assertTrue(self.store.discard(self.upload))
        self.assertFalse(self.store.discard(self.upload))
        new_upload = self.store.create(len(self.data), hashlib.sha256(self.data).hexdigest())
        self.store.append(new_upload, 0, self.data)
        self.assertEqual(self.store.finish(new_upload).read_bytes(), self.data)
        with self.assertRaisesRegex(module.UploadError, 'UPLOAD_CLOSED'):
            self.store.discard(new_upload)

    def test_failed_discard_stays_closed_and_retries_without_affecting_other_accounts(self):
        owner_a, owner_b = 'a' * 32, 'b' * 32
        digest = hashlib.sha256(self.data).hexdigest()
        upload = self.store.create(len(self.data), digest, 'discard-request', owner_a)
        self.store.append(upload, 0, self.data[:5], owner_a)
        path = self.store._path(upload)
        with patch.object(type(path), 'unlink', side_effect=PermissionError('locked')):
            with self.assertRaisesRegex(module.UploadError, 'DISCARD_PENDING'):
                self.store.discard(upload, owner_a)
        for action in (lambda: self.store.status(upload, owner_a),
                       lambda: self.store.create(len(self.data), digest, 'discard-request', owner_a)):
            with self.assertRaisesRegex(module.UploadError, 'UPLOAD_DISCARDED'):
                action()
        for action in (lambda: self.store.append(upload, 5, self.data[5:], owner_a),
                       lambda: self.store.finish(upload, owner_id=owner_a)):
            with self.assertRaisesRegex(module.UploadError, 'UPLOAD_CLOSED'):
                action()
        with self.assertRaisesRegex(module.UploadError, 'NOT_FOUND'):
            self.store.status(upload, owner_b)
        self.assertFalse(self.store.discard(upload, owner_b))
        self.assertTrue(path.exists())
        # Legacy finish code could update any non-COMPLETE state to COMPLETE.
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'UPLOAD_DISCARDED'):
            with self.store.connect() as db:
                db.execute("UPDATE uploads SET state='COMPLETE' WHERE id=?", (upload,))
        self.assertTrue(self.store.discard(upload, owner_a))
        self.assertFalse(path.exists())
        self.assertNotEqual(self.store.create(len(self.data), digest, 'discard-request', owner_a), upload)

    def test_finish_and_discard_concurrently_never_remove_a_completed_upload(self):
        self.store.append(self.upload, 0, self.data)
        def finish():
            try:
                self.store.finish(self.upload)
                return 'finished'
            except module.UploadError as exc:
                return str(exc)
        def discard():
            try:
                return 'discarded' if self.store.discard(self.upload) else 'missing'
            except module.UploadError as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(finish), pool.submit(discard)
            result = (first.result(), second.result())
        if result[0] == 'finished':
            self.assertEqual(result[1], 'UPLOAD_CLOSED')
            self.assertEqual(self.store.completed_path(self.upload).read_bytes(), self.data)
        else:
            self.assertIn(result[0], ('UPLOAD_CLOSED', 'NOT_FOUND'))
            self.assertEqual(result[1], 'discarded')
            self.assertFalse(self.store._path(self.upload).exists())

    def test_create_retry_is_idempotent_and_rejects_changed_metadata(self):
        digest = hashlib.sha256(self.data).hexdigest()
        first = self.store.create(len(self.data), digest, 'request-key')
        self.assertEqual(first, self.store.create(len(self.data), digest, 'request-key'))
        with self.assertRaisesRegex(module.UploadError, 'IDEMPOTENCY_CONFLICT'):
            self.store.create(len(self.data) + 1, digest, 'request-key')

    def test_opt_in_concurrent_creates_join_only_same_account_and_file(self):
        owner_a, owner_b = 'a' * 32, 'b' * 32
        digest = hashlib.sha256(self.data).hexdigest()
        def create(key):
            return self.store.create(len(self.data), digest, key, owner_a, join_existing=True)
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(create, ('one', 'two', 'three', 'four')))
        self.assertEqual(len(set(ids)), 1)
        shared = ids[0]
        self.store.append(shared, 0, self.data[:5], owner_a)
        self.assertEqual(create('five'), shared)
        self.assertEqual(self.store.create(len(self.data), digest, 'local-join', join_existing=True), self.upload)
        self.assertNotEqual(self.store.create(len(self.data), digest, 'other', owner_b, join_existing=True), shared)
        self.assertNotEqual(self.store.create(len(self.data), hashlib.sha256(b'x' * len(self.data)).hexdigest(),
                                              'different', owner_a, join_existing=True), shared)
        separate = self.store.create(len(self.data), digest, 'legacy-client', owner_a)
        self.assertNotEqual(separate, shared)
        self.assertEqual(self.store.create(len(self.data), digest, 'legacy-client', owner_a, join_existing=True), separate)
        self.assertTrue(self.store.discard(shared, owner_a))
        with self.assertRaisesRegex(module.UploadError, 'NOT_FOUND'):
            self.store.status(shared, owner_a)
        self.assertIsNotNone(self.store.status(separate, owner_a))

    def test_opt_in_creates_join_across_processes(self):
        digest = hashlib.sha256(self.data).hexdigest()
        script = ('import sys; from apps.api.local_uploads import LocalUploads; from pathlib import Path; '
                  'store=LocalUploads(Path(sys.argv[1])); '
                  'print(store.create(int(sys.argv[2]),sys.argv[3],sys.argv[4],sys.argv[5],join_existing=True))')
        root = Path(__file__).resolve().parents[1]
        processes = [subprocess.Popen([sys.executable, '-c', script, str(self.store.root), str(len(self.data)), digest,
                                       'process-' + str(index), 'a' * 32], cwd=root,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) for index in range(4)]
        ids = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=30)
            self.assertEqual(process.returncode, 0, stderr.decode(errors='replace'))
            ids.append(stdout.decode('ascii').strip())
        self.assertEqual(len(set(ids)), 1)

    def test_legacy_upload_database_gains_join_index_without_changing_existing_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            digest = hashlib.sha256(self.data).hexdigest()
            old_id = 'f' * 32
            with closing(sqlite3.connect(root / 'uploads.sqlite')) as db:
                db.execute("CREATE TABLE uploads (id TEXT PRIMARY KEY, size INTEGER NOT NULL, digest TEXT NOT NULL, "
                           "offset INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'OPEN')")
                db.execute('INSERT INTO uploads (id,size,digest) VALUES (?,?,?)', (old_id, len(self.data), digest))
                db.commit()
            store = module.LocalUploads(root)
            self.assertEqual(store.create(len(self.data), digest, 'new-client', join_existing=True), old_id)
            self.assertEqual(store.status(old_id)['offset'], 0)

    def test_join_skips_expired_discarding_completed_and_missing_uploads(self):
        owner = 'a' * 32
        digest = hashlib.sha256(self.data).hexdigest()
        for state in ('expired', 'discarding', 'complete', 'missing', 'truncated', 'oversized', 'directory'):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as tmp:
                store = module.LocalUploads(Path(tmp))
                old = store.create(len(self.data), digest, 'old', owner)
                store.append(old, 0, self.data[:5], owner)
                if state == 'complete':
                    store.append(old, 5, self.data[5:], owner)
                    store.finish(old, owner_id=owner)
                elif state == 'missing':
                    store._path(old).unlink()
                elif state == 'truncated':
                    store._path(old).write_bytes(self.data[:4])
                elif state == 'oversized':
                    store._path(old).write_bytes(b'x' * (len(self.data) + 1))
                elif state == 'directory':
                    store._path(old).unlink()
                    store._path(old).mkdir()
                else:
                    with store.connect() as db:
                        if state == 'expired':
                            db.execute('UPDATE uploads SET expires_at=unixepoch()-1 WHERE id=?', (old,))
                        else:
                            db.execute("UPDATE uploads SET state='DISCARDING' WHERE id=?", (old,))
                current = store.create(len(self.data), digest, 'new', owner, join_existing=True)
                self.assertNotEqual(old, current)
                if state == 'discarding':
                    with self.assertRaisesRegex(module.UploadError, 'UPLOAD_DISCARDED'):
                        store.create(len(self.data), digest, 'old', owner, join_existing=True)
                else:
                    self.assertEqual(store.create(len(self.data), digest, 'old', owner, join_existing=True), old)
                with store.connect() as db:
                    self.assertIsNotNone(db.execute('SELECT 1 FROM uploads WHERE id=?', (old,)).fetchone())

    def test_removed_session_releases_its_request_key_but_completed_session_does_not(self):
        digest = hashlib.sha256(self.data).hexdigest()
        expired = self.store.create(len(self.data), digest, 'expired-key')
        completed = self.store.create(len(self.data), digest, 'complete-key')
        self.store.append(completed, 0, self.data)
        self.store.finish(completed)
        with self.store.connect() as db:
            db.execute('UPDATE uploads SET expires_at=unixepoch()-1 WHERE id=?', (expired,))
        self.assertEqual(self.store.cleanup_expired(), 1)
        self.assertNotEqual(self.store.create(len(self.data), digest, 'expired-key'), expired)
        self.assertEqual(self.store.create(len(self.data), digest, 'complete-key'), completed)
        discarded = self.store.create(len(self.data), digest, 'discard-key')
        self.store.discard(discarded)
        self.assertNotEqual(self.store.create(len(self.data), digest, 'discard-key'), discarded)
