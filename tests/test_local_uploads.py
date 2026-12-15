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
