"""Single-host resumable upload storage prototype, without authentication or HTTP."""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path

MAX_SIZE = 1024 ** 3
MAX_CHUNK = 8 * 1024 * 1024


class UploadError(ValueError):
    pass


class LocalUploads:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / 'uploads.sqlite'
        with self.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS uploads (
                id TEXT PRIMARY KEY, size INTEGER NOT NULL, digest TEXT NOT NULL,
                offset INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'OPEN')''')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _path(self, upload_id: str) -> Path:
        if not re.fullmatch(r'[0-9a-f]{32}', upload_id):
            raise UploadError('NOT_FOUND')
        return self.root / (upload_id + '.bin')

    def create(self, size: int, digest: str) -> str:
        if type(size) is not int or not 0 < size <= MAX_SIZE or not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise UploadError('INVALID_METADATA')
        upload_id = uuid.uuid4().hex
        with self.connect() as db:
            db.execute('INSERT INTO uploads (id,size,digest) VALUES (?,?,?)', (upload_id, size, digest))
        return upload_id

    def status(self, upload_id: str) -> dict:
        self._path(upload_id)
        with self.connect() as db:
            row = db.execute('SELECT size, offset, state FROM uploads WHERE id=?', (upload_id,)).fetchone()
        if not row:
            raise UploadError('NOT_FOUND')
        return dict(row)

    def append(self, upload_id: str, offset: int, chunk: bytes) -> int:
        path = self._path(upload_id)
        if not chunk or len(chunk) > MAX_CHUNK:
            raise UploadError('INVALID_CHUNK')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM uploads WHERE id=?', (upload_id,)).fetchone()
            if not row:
                raise UploadError('NOT_FOUND')
            if row['state'] != 'OPEN':
                raise UploadError('UPLOAD_CLOSED')
            if offset != row['offset']:
                raise UploadError('OFFSET_CONFLICT')
            if offset + len(chunk) > row['size']:
                raise UploadError('SIZE_EXCEEDED')
            # A crash may leave uncommitted bytes on disk; discard them before retry.
            with path.open('r+b' if path.exists() else 'w+b') as file:
                file.seek(0, os.SEEK_END)
                if file.tell() < offset:
                    raise UploadError('DATA_MISSING')
                file.truncate(offset)
                file.seek(offset)
                file.write(chunk)
                file.flush()
                os.fsync(file.fileno())
            new_offset = offset + len(chunk)
            db.execute('UPDATE uploads SET offset=? WHERE id=?', (new_offset, upload_id))
            return new_offset

    def finish(self, upload_id: str) -> Path:
        path = self._path(upload_id)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM uploads WHERE id=?', (upload_id,)).fetchone()
            if not row:
                raise UploadError('NOT_FOUND')
            if row['state'] == 'COMPLETE':
                return path
            if row['offset'] != row['size'] or not path.is_file():
                raise UploadError('INCOMPLETE')
            digest = hashlib.sha256()
            with path.open('rb') as file:
                while block := file.read(1024 * 1024):
                    digest.update(block)
            if path.stat().st_size != row['size'] or digest.hexdigest() != row['digest']:
                raise UploadError('DIGEST_MISMATCH')
            db.execute("UPDATE uploads SET state='COMPLETE' WHERE id=?", (upload_id,))
            return path
