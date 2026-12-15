import hashlib
import importlib.util
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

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
        self.assertEqual(completed_path.read_bytes(), self.data)
        self.assertEqual(self.store.status(complete)['state'], 'COMPLETE')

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

    def test_create_retry_is_idempotent_and_rejects_changed_metadata(self):
        digest = hashlib.sha256(self.data).hexdigest()
        first = self.store.create(len(self.data), digest, 'request-key')
        self.assertEqual(first, self.store.create(len(self.data), digest, 'request-key'))
        with self.assertRaisesRegex(module.UploadError, 'IDEMPOTENCY_CONFLICT'):
            self.store.create(len(self.data) + 1, digest, 'request-key')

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
