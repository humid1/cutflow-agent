"""Single-host resumable upload storage prototype, without authentication or HTTP."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable
if __package__:
    from .owner_scope import key_hash, require_owner_or_legacy, scoped_key, valid_owner
else:
    from owner_scope import key_hash, require_owner_or_legacy, scoped_key, valid_owner

MAX_SIZE = 1024 ** 3
MAX_CHUNK = 8 * 1024 * 1024
INTEGRITY_MERGE_BYTES = 64 * 1024
UPLOAD_TTL_SECONDS = 24 * 60 * 60
REQUEST_KEY_RETENTION_SECONDS = 30 * 24 * 60 * 60
_OWNER_UNCHECKED = object()


class UploadError(ValueError):
    pass


class LocalUploads:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / 'uploads.sqlite'
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('''CREATE TABLE IF NOT EXISTS uploads (
                id TEXT PRIMARY KEY, size INTEGER NOT NULL, digest TEXT NOT NULL,
                offset INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'OPEN')''')
            db.execute('''CREATE TABLE IF NOT EXISTS upload_requests (
                request_key TEXT PRIMARY KEY, size INTEGER NOT NULL, digest TEXT NOT NULL, upload_id TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS retired_upload_request_keys (
                key_hash TEXT PRIMARY KEY, retired_at INTEGER NOT NULL)''')
            if 'expires_at' not in {row['name'] for row in db.execute('PRAGMA table_info(uploads)')}:
                db.execute('ALTER TABLE uploads ADD COLUMN expires_at INTEGER NOT NULL DEFAULT 0')
                db.execute('UPDATE uploads SET expires_at=unixepoch()+? WHERE expires_at=0', (UPLOAD_TTL_SECONDS,))
            if 'owner_id' not in {row['name'] for row in db.execute('PRAGMA table_info(uploads)')}:
                db.execute('ALTER TABLE uploads ADD COLUMN owner_id TEXT')
            integrity_exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upload_integrity'").fetchone()
            segments_exist = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upload_integrity_segments'").fetchone()
            if bool(integrity_exists) != bool(segments_exist):
                raise UploadError('INTEGRITY_STATE_INVALID')
            if not integrity_exists:
                db.execute('''CREATE TABLE upload_integrity (
                    upload_id TEXT PRIMARY KEY REFERENCES uploads(id) ON DELETE CASCADE,
                    legacy_prefix INTEGER NOT NULL)''')
                db.execute('''CREATE TABLE upload_integrity_segments (
                    upload_id TEXT NOT NULL REFERENCES upload_integrity(upload_id) ON DELETE CASCADE,
                    start_offset INTEGER NOT NULL, end_offset INTEGER NOT NULL, sha256 TEXT NOT NULL,
                    PRIMARY KEY(upload_id, start_offset))''')
                # Existing bytes were committed before evidence existed; never
                # infer their correctness from the current file.
                db.execute("INSERT INTO upload_integrity SELECT id, offset FROM uploads WHERE state='OPEN'")
            db.execute('CREATE INDEX IF NOT EXISTS uploads_owner_idx ON uploads(owner_id, id)')
            db.execute('CREATE INDEX IF NOT EXISTS uploads_resume_idx ON uploads(owner_id, state, digest, size, expires_at)')
            # Older API processes do not recognize DISCARDING and could try to
            # finish it. Keep the committed discard state irreversible even if
            # such a process is accidentally left running during an upgrade.
            db.execute("""CREATE TRIGGER IF NOT EXISTS upload_discard_barrier
                BEFORE UPDATE ON uploads WHEN OLD.state='DISCARDING'
                BEGIN SELECT RAISE(ABORT, 'UPLOAD_DISCARDED'); END""")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA secure_delete=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    def _path(self, upload_id: str) -> Path:
        if not re.fullmatch(r'[0-9a-f]{32}', upload_id):
            raise UploadError('NOT_FOUND')
        return self.root / (upload_id + '.bin')

    def create(self, size: int, digest: str, request_key: str | None = None, owner_id: str | None = None,
               join_existing: bool = False) -> str:
        if type(size) is not int or not 0 < size <= MAX_SIZE or not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise UploadError('INVALID_METADATA')
        if type(join_existing) is not bool:
            raise UploadError('INVALID_METADATA')
        try:
            require_owner_or_legacy(owner_id)
            request_key = scoped_key(request_key, owner_id, 'upload-request')
        except ValueError as exc:
            raise UploadError('INVALID_METADATA') from exc
        upload_id = uuid.uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if request_key is not None:
                request_hash = key_hash(request_key)
                if db.execute('SELECT 1 FROM retired_upload_request_keys WHERE key_hash=?', (request_hash,)).fetchone():
                    raise UploadError('UPLOAD_CLOSED')
                old = db.execute('SELECT * FROM upload_requests WHERE request_key=?', (request_key,)).fetchone()
                if old:
                    if old['size'] != size or old['digest'] != digest:
                        raise UploadError('IDEMPOTENCY_CONFLICT')
                    existing = db.execute('SELECT owner_id, state FROM uploads WHERE id=?', (old['upload_id'],)).fetchone()
                    if existing is None or existing['owner_id'] != owner_id:
                        raise UploadError('IDEMPOTENCY_CONFLICT')
                    if existing['state'] == 'DISCARDING':
                        raise UploadError('UPLOAD_DISCARDED')
                    return old['upload_id']
            if join_existing:
                candidates = db.execute("SELECT id, offset FROM uploads WHERE owner_id IS ? AND state='OPEN' "
                    'AND size=? AND digest=? AND expires_at>unixepoch() ORDER BY offset DESC, id',
                    (owner_id, size, digest))
                for candidate in candidates:
                    existing_id, offset = candidate['id'], candidate['offset']
                    if not valid_owner(existing_id) or type(offset) is not int or not 0 <= offset <= size:
                        continue
                    path = self._path(existing_id)
                    try:
                        if path.is_symlink() or getattr(os.path, 'isjunction', lambda _: False)(path):
                            continue
                        if path.exists():
                            if not path.is_file():
                                continue
                            length = path.stat().st_size
                            if length < offset or length > size or (offset == size and length != size):
                                continue
                        elif offset != 0:
                            continue
                    except OSError:
                        continue
                    if request_key is not None:
                        db.execute('INSERT INTO upload_requests VALUES (?,?,?,?)', (request_key, size, digest, existing_id))
                    return existing_id
            db.execute('INSERT INTO uploads (id,size,digest,expires_at,owner_id) VALUES (?,?,?,unixepoch()+?,?)',
                       (upload_id, size, digest, UPLOAD_TTL_SECONDS, owner_id))
            db.execute('INSERT INTO upload_integrity (upload_id, legacy_prefix) VALUES (?,0)', (upload_id,))
            if request_key is not None:
                db.execute('INSERT INTO upload_requests VALUES (?,?,?,?)', (request_key, size, digest, upload_id))
        return upload_id

    def owned_by(self, upload_id: str, owner_id: str) -> bool:
        if not valid_owner(upload_id) or not valid_owner(owner_id):
            return False
        with self.connect() as db:
            return db.execute('SELECT 1 FROM uploads WHERE id=? AND owner_id=?', (upload_id, owner_id)).fetchone() is not None

    def status(self, upload_id: str, owner_id: str | None = None) -> dict:
        require_owner_or_legacy(owner_id)
        self._path(upload_id)
        with self.connect() as db:
            row = db.execute('SELECT owner_id, size, digest, offset, state, expires_at, unixepoch() AS now FROM uploads WHERE id=?', (upload_id,)).fetchone()
        if not row or (owner_id is not None and row['owner_id'] != owner_id):
            raise UploadError('NOT_FOUND')
        if row['state'] == 'DISCARDING':
            raise UploadError('UPLOAD_DISCARDED')
        if row['state'] == 'OPEN' and row['expires_at'] <= row['now']:
            raise UploadError('EXPIRED')
        return {**{key: row[key] for key in ('size', 'offset', 'state', 'expires_at')}, 'sha256': row['digest']}

    def append(self, upload_id: str, offset: int, chunk: bytes, owner_id: str | None = None) -> int:
        require_owner_or_legacy(owner_id)
        path = self._path(upload_id)
        if not chunk or len(chunk) > MAX_CHUNK:
            raise UploadError('INVALID_CHUNK')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT *, unixepoch() AS now FROM uploads WHERE id=?', (upload_id,)).fetchone()
            if not row or (owner_id is not None and row['owner_id'] != owner_id):
                raise UploadError('NOT_FOUND')
            if row['state'] != 'OPEN':
                raise UploadError('UPLOAD_CLOSED')
            if row['expires_at'] <= row['now']:
                raise UploadError('EXPIRED')
            if offset != row['offset']:
                raise UploadError('OFFSET_CONFLICT')
            if offset + len(chunk) > row['size']:
                raise UploadError('SIZE_EXCEEDED')
            integrity = db.execute('SELECT legacy_prefix FROM upload_integrity WHERE upload_id=?', (upload_id,)).fetchone()
            last = db.execute('SELECT start_offset, end_offset, sha256 FROM upload_integrity_segments '
                              'WHERE upload_id=? ORDER BY start_offset DESC LIMIT 1', (upload_id,)).fetchone()
            if (integrity is None or type(integrity['legacy_prefix']) is not int
                    or not 0 <= integrity['legacy_prefix'] <= offset
                    or (last is None and integrity['legacy_prefix'] != offset)
                    or (last is not None and (type(last['start_offset']) is not int or type(last['end_offset']) is not int
                        or not integrity['legacy_prefix'] <= last['start_offset'] < last['end_offset'] == offset
                        or last['end_offset'] - last['start_offset'] > MAX_CHUNK
                        or not isinstance(last['sha256'], str) or not re.fullmatch(r'[0-9a-f]{64}', last['sha256'])))):
                raise UploadError('INTEGRITY_STATE_INVALID')
            merge = bool(last and offset - last['start_offset'] + len(chunk) <= INTEGRITY_MERGE_BYTES)
            # A crash may leave uncommitted bytes on disk; discard them before retry.
            try:
                file = path.open('r+b')
            except FileNotFoundError:
                if offset:
                    raise UploadError('DATA_MISSING') from None
                try:
                    file = path.open('x+b')
                except FileExistsError:
                    file = path.open('r+b')
            with file:
                file.seek(0, os.SEEK_END)
                if file.tell() < offset:
                    raise UploadError('DATA_MISSING')
                prefix = b''
                if last:
                    file.seek(last['start_offset'])
                    prior = file.read(offset - last['start_offset'])
                    if len(prior) != offset - last['start_offset'] or hashlib.sha256(prior).hexdigest() != last['sha256']:
                        raise UploadError('PREFIX_CORRUPT')
                    if merge:
                        prefix = prior
                file.truncate(offset)
                file.seek(offset)
                file.write(chunk)
                file.flush()
                os.fsync(file.fileno())
            new_offset = offset + len(chunk)
            if merge:
                db.execute('UPDATE upload_integrity_segments SET end_offset=?, sha256=? WHERE upload_id=? AND start_offset=?',
                           (new_offset, hashlib.sha256(prefix + chunk).hexdigest(), upload_id, last['start_offset']))
            else:
                db.execute('INSERT INTO upload_integrity_segments VALUES (?,?,?,?)',
                           (upload_id, offset, new_offset, hashlib.sha256(chunk).hexdigest()))
            db.execute('UPDATE uploads SET offset=? WHERE id=?', (new_offset, upload_id))
            return new_offset

    def finish(self, upload_id: str, validate: Callable[[Path], object] | None = None, owner_id: str | None = None) -> Path:
        require_owner_or_legacy(owner_id)
        path = self._path(upload_id)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT *, unixepoch() AS now FROM uploads WHERE id=?', (upload_id,)).fetchone()
            if not row or (owner_id is not None and row['owner_id'] != owner_id):
                raise UploadError('NOT_FOUND')
            if row['state'] == 'COMPLETE':
                if validate is not None:
                    validate(path)
                return path
            if row['state'] != 'OPEN':
                raise UploadError('UPLOAD_CLOSED')
            if row['expires_at'] <= row['now']:
                raise UploadError('EXPIRED')
            if row['offset'] != row['size'] or not path.is_file():
                raise UploadError('INCOMPLETE')
            digest = hashlib.sha256()
            with path.open('rb') as file:
                while block := file.read(1024 * 1024):
                    digest.update(block)
            if path.stat().st_size != row['size'] or digest.hexdigest() != row['digest']:
                raise UploadError('DIGEST_MISMATCH')
            if validate is not None:
                validate(path)
            if db.execute('SELECT unixepoch()').fetchone()[0] >= row['expires_at']:
                raise UploadError('EXPIRED')
            db.execute("UPDATE uploads SET state='COMPLETE' WHERE id=?", (upload_id,))
            db.execute('DELETE FROM upload_integrity WHERE upload_id=?', (upload_id,))
            return path

    def discard(self, upload_id: str, owner_id: str | None = None) -> bool:
        """Persist discard intent before removing an unfinished upload's file."""
        require_owner_or_legacy(owner_id)
        path = self._path(upload_id)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT state, owner_id FROM uploads WHERE id=?', (upload_id,)).fetchone()
            if not row or (owner_id is not None and row['owner_id'] != owner_id):
                return False
            if row['state'] not in ('OPEN', 'DISCARDING'):
                raise UploadError('UPLOAD_CLOSED')
            db.execute("UPDATE uploads SET state='DISCARDING' WHERE id=? AND state='OPEN'", (upload_id,))
        try:
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                if db.execute("SELECT 1 FROM uploads WHERE id=? AND state='DISCARDING'", (upload_id,)).fetchone():
                    path.unlink(missing_ok=True)
                    db.execute('DELETE FROM upload_requests WHERE upload_id=?', (upload_id,))
                    db.execute("DELETE FROM uploads WHERE id=? AND state='DISCARDING'", (upload_id,))
        except OSError:
            raise UploadError('DISCARD_PENDING') from None
        return True

    def completed_path(self, upload_id: str, owner_id: str | None = None) -> Path:
        require_owner_or_legacy(owner_id)
        path = self._path(upload_id)
        with self.connect() as db:
            row = db.execute('SELECT state, owner_id FROM uploads WHERE id=?', (upload_id,)).fetchone()
        if row is None or (owner_id is not None and row['owner_id'] != owner_id):
            raise UploadError('NOT_FOUND')
        if row['state'] != 'COMPLETE':
            raise UploadError('INCOMPLETE')
        if not path.is_file():
            raise UploadError('DATA_MISSING')
        return path

    def retired_owner(self, upload_id: str) -> tuple[bool, str | None]:
        """Return whether the upload record exists and its owner for cleanup checks."""
        self._path(upload_id)
        with self.connect() as db:
            row = db.execute('SELECT owner_id FROM uploads WHERE id=?', (upload_id,)).fetchone()
        return (row is not None, row['owner_id'] if row is not None else None)

    def erase_retired(self, upload_id: str, expected_owner=_OWNER_UNCHECKED) -> bool:
        """Remove one already-retired completed upload, safely retrying a partial removal."""
        path = self._path(upload_id)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT state, owner_id FROM uploads WHERE id=?', (upload_id,)).fetchone()
            if row is None:
                if (db.execute('SELECT 1 FROM upload_requests WHERE upload_id=?', (upload_id,)).fetchone()
                        or db.execute('SELECT 1 FROM upload_integrity WHERE upload_id=?', (upload_id,)).fetchone()
                        or db.execute('SELECT 1 FROM upload_integrity_segments WHERE upload_id=?', (upload_id,)).fetchone()):
                    return False
                return not path.exists() and not path.is_symlink() and not getattr(os.path, 'isjunction', lambda _: False)(path)
            if row['state'] != 'COMPLETE':
                return False
            if expected_owner is not _OWNER_UNCHECKED and row['owner_id'] != expected_owner:
                return False
            if path.is_symlink() or getattr(os.path, 'isjunction', lambda _: False)(path):
                return False
            if path.exists():
                if not path.is_file() or path.resolve().parent != self.root:
                    return False
                path.unlink()
            for request in db.execute('SELECT request_key FROM upload_requests WHERE upload_id=?', (upload_id,)).fetchall():
                request_hash = key_hash(request['request_key'])
                db.execute('INSERT OR IGNORE INTO retired_upload_request_keys (key_hash, retired_at) VALUES (?, unixepoch())',
                           (request_hash,))
            db.execute('DELETE FROM upload_requests WHERE upload_id=?', (upload_id,))
            db.execute('DELETE FROM uploads WHERE id=?', (upload_id,))
            return True

    def prune_retired_request_keys(self, retention_seconds: int = REQUEST_KEY_RETENTION_SECONDS) -> int:
        """Forget upload replay tombstones after the documented retention period."""
        if type(retention_seconds) is not int or retention_seconds <= 0:
            raise ValueError('Invalid retention period')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            return db.execute('DELETE FROM retired_upload_request_keys WHERE retired_at <= unixepoch()-?',
                              (retention_seconds,)).rowcount

    def cleanup_expired(self) -> int:
        """Clean expired or discarded sessions; leave locked files for the next pass."""
        with self.connect() as db:
            ids = [row['id'] for row in db.execute(
                "SELECT id FROM uploads WHERE state='DISCARDING' OR (state='OPEN' AND expires_at<=unixepoch())").fetchall()]
        removed = 0
        for upload_id in ids:
            if not valid_owner(upload_id):
                logging.warning('A pending upload cleanup has an invalid identifier; manual review required')
                continue
            try:
                with self.connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    eligible = db.execute("SELECT 1 FROM uploads WHERE id=? AND (state='DISCARDING' OR "
                                          "(state='OPEN' AND expires_at<=unixepoch()))", (upload_id,)).fetchone()
                    if not eligible:
                        continue
                    self._path(upload_id).unlink(missing_ok=True)
                    db.execute('DELETE FROM upload_requests WHERE upload_id=?', (upload_id,))
                    db.execute('DELETE FROM uploads WHERE id=?', (upload_id,))
                    removed += 1
            except OSError:
                # Do not reveal local paths or identifiers in logs.
                logging.warning('Could not clean a pending upload; will retry')
        return removed
