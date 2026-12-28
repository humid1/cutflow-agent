"""Create, verify and restore offline local instance backups into new directories."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import time
import uuid
from contextlib import ExitStack, closing
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'apps' / 'api'))
from instance_identity import (InstanceError, MARKER, RECOVERY_MARKER, RESTORE_SENTINEL,
                               _check_incomplete, _verify_details, _verify_values, components, verify_expected)
from local_jobs import LocalJobs
from local_uploads import MAX_CHUNK

FORMAT = 'cutflow-offline-backup-v1'
BACKUP_SENTINEL = '.cutflow-backup-incomplete'
RESTORED_MANIFEST = '.cutflow-restored-manifest.json'
RESTORED_FORMAT = 'cutflow-restored-v1'
HEX32 = re.compile(r'^[0-9a-f]{32}$')
HEX64 = re.compile(r'^[0-9a-f]{64}$')
MAX_ENTRIES = 100000
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
SNAPSHOT_BUSY_TIMEOUT_SECONDS = 5
WINDOWS_RESERVED = re.compile(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$', re.I)


class BackupError(ValueError):
    pass


def _linked(path: Path) -> bool:
    return path.is_symlink() or getattr(os.path, 'isjunction', lambda _: False)(path)


def _safe_relative(value: str) -> PurePosixPath:
    if not isinstance(value, str) or not value or '\\' in value or ':' in value or '\x00' in value:
        raise BackupError('BACKUP_PATH_INVALID')
    parts = value.split('/')
    if any(not part or part in ('.', '..') or part.endswith((' ', '.')) or WINDOWS_RESERVED.fullmatch(part)
           or any(ord(c) < 32 for c in part) for part in parts):
        raise BackupError('BACKUP_PATH_INVALID')
    return PurePosixPath(value)


def _digest(path: Path) -> tuple[int, str]:
    if _linked(path):
        raise BackupError('BACKUP_LINK_REFUSED')
    before = path.stat()
    if not stat.S_ISREG(before.st_mode):
        raise BackupError('BACKUP_FILE_INVALID')
    digest = hashlib.sha256()
    size = 0
    with path.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino) or size != before.st_size:
        raise BackupError('BACKUP_SOURCE_CHANGED')
    return size, digest.hexdigest()


def _tree(root: Path, prefix: str, exclude: set[str] | None = None) -> tuple[list[str], dict[str, dict]]:
    if _linked(root) or not root.is_dir():
        raise BackupError('BACKUP_DIRECTORY_INVALID')
    dirs = [prefix]
    files = {}
    def visit(directory: Path, relative: str):
        for entry in sorted(directory.iterdir(), key=lambda p: p.name):
            if relative == prefix and exclude and entry.name in exclude:
                continue
            name = relative + '/' + entry.name
            _safe_relative(name)
            if _linked(entry):
                raise BackupError('BACKUP_LINK_REFUSED')
            metadata = entry.lstat()
            if stat.S_ISDIR(metadata.st_mode):
                dirs.append(name)
                visit(entry, name)
            elif stat.S_ISREG(metadata.st_mode):
                size, digest = _digest(entry)
                files[name] = {'path': name, 'size': size, 'sha256': digest}
            else:
                raise BackupError('BACKUP_FILE_INVALID')
            if len(dirs) + len(files) > MAX_ENTRIES:
                raise BackupError('BACKUP_TOO_MANY_ENTRIES')
    visit(root, prefix)
    return dirs, files


def _copy_file(source: Path, target: Path, expected: dict) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if _linked(source):
        raise BackupError('BACKUP_LINK_REFUSED')
    digest = hashlib.sha256()
    size = 0
    with source.open('rb') as src, target.open('xb') as dst:
        while chunk := src.read(1024 * 1024):
            dst.write(chunk)
            digest.update(chunk)
            size += len(chunk)
        dst.flush()
        os.fsync(dst.fileno())
    if size != expected['size'] or digest.hexdigest() != expected['sha256']:
        raise BackupError('BACKUP_SOURCE_CHANGED')


def _check_database(path: Path) -> None:
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro&immutable=1', uri=True, timeout=10)) as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or db.execute('PRAGMA foreign_key_check').fetchone() is not None:
            raise BackupError('BACKUP_DATABASE_INVALID')


def _job_ownership_issues(job, projects, uploads):
    for field in ('payload', 'result'):
        if field == 'result' and job[field] is None:
            continue
        try:
            document = json.loads(job[field])
        except (TypeError, ValueError):
            yield {'field': field, 'reason': 'DOCUMENT_INVALID'}
            continue
        if not isinstance(document, dict):
            yield {'field': field, 'reason': 'DOCUMENT_INVALID'}
            continue
        references = [('projectId', projects, 'projects')]
        if field == 'payload':
            references.append(('uploadId', uploads, 'uploads'))
        for key, db, table in references:
            subject = document.get(key)
            if subject is None:
                continue
            location = field + '.' + key
            if not isinstance(subject, str) or not HEX32.fullmatch(subject):
                yield {'field': location, 'reason': 'REFERENCE_INVALID'}
                continue
            record = db.execute(f'SELECT owner_id FROM {table} WHERE id=?', (subject,)).fetchone()
            if record is None:
                yield {'field': location, 'reason': 'TARGET_MISSING', 'subjectId': subject}
            elif record['owner_id'] != job['owner_id']:
                yield {'field': location, 'reason': 'OWNER_MISMATCH', 'subjectId': subject}


def _validate_job_ownership(jobs, projects, uploads) -> None:
    """Reject identifiable cross-owner links; missing historical targets remain unknown."""
    for job in jobs.execute('SELECT owner_id, payload, result FROM jobs'):
        if any(issue['reason'] == 'OWNER_MISMATCH' for issue in _job_ownership_issues(job, projects, uploads)):
            raise BackupError('BACKUP_JOB_OWNERSHIP_MISMATCH')


def _diagnostic_page(projects: Path, jobs: Path, uploads: Path, limit: int, after: str | None) -> dict:
    if (type(limit) is not int or not 1 <= limit <= 200 or
            (after is not None and (not isinstance(after, str) or not HEX32.fullmatch(after)))):
        raise BackupError('DIAGNOSTIC_PAGE_INVALID')
    with ExitStack() as stack:
        def read_db(path):
            db = stack.enter_context(closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)))
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            return db
        project_db, job_db, upload_db = read_db(projects), read_db(jobs), read_db(uploads / 'uploads.sqlite')
        rows = (job_db.execute('SELECT id, owner_id, payload, result FROM jobs ORDER BY id') if after is None else
                job_db.execute('SELECT id, owner_id, payload, result FROM jobs WHERE id>? ORDER BY id', (after,)))
        entries = []
        next_after = None
        for job in rows:
            if not isinstance(job['id'], str) or not HEX32.fullmatch(job['id']):
                raise BackupError('DIAGNOSTIC_JOB_ID_INVALID')
            issues = list(_job_ownership_issues(job, project_db, upload_db))
            if not issues:
                continue
            if len(entries) == limit:
                next_after = entries[-1]['jobId']
                break
            entries.append({'jobId': job['id'], 'issues': issues})
    return {'status': 'review', 'items': entries, 'nextAfter': next_after,
            'note': '只读跨库观察，不证明目标缺失原因、任务可用或所有写入者已停止。'}


def diagnose_job_ownership(projects: Path, jobs: Path, uploads: Path, artifacts: Path, auth: Path | None,
                           instance_id: str | None, recovery_id: str | None, confirm_offline: bool,
                           confirm_no_auth: bool = False, limit: int = 50, after: str | None = None) -> dict:
    if not confirm_offline:
        raise BackupError('OFFLINE_CONFIRMATION_REQUIRED')
    if auth is None and not confirm_no_auth:
        raise BackupError('BACKUP_AUTH_CONFIGURATION_UNCONFIRMED')
    items = components(projects, jobs, uploads, artifacts, auth)
    verify_expected(items, instance_id, recovery_id, auth is not None, auth is None and confirm_no_auth)
    report = _diagnostic_page(projects, jobs, uploads, limit, after)
    verify_expected(items, instance_id, recovery_id, auth is not None, auth is None and confirm_no_auth)
    return report


def _verify_upload_prefix(db, path: Path, upload_id: str, offset: int, has_integrity: bool) -> int:
    if not has_integrity:
        return offset
    metadata = db.execute('SELECT legacy_prefix FROM upload_integrity WHERE upload_id=?', (upload_id,)).fetchone()
    if metadata is None or type(metadata['legacy_prefix']) is not int or not 0 <= metadata['legacy_prefix'] <= offset:
        raise BackupError('BACKUP_UPLOAD_INVALID')
    cursor = metadata['legacy_prefix']
    segments = db.execute('SELECT start_offset, end_offset, sha256 FROM upload_integrity_segments '
                          'WHERE upload_id=? ORDER BY start_offset', (upload_id,))
    with ExitStack() as stack:
        stream = None
        for segment in segments:
            start, end, digest = segment['start_offset'], segment['end_offset'], segment['sha256']
            if (type(start) is not int or type(end) is not int or start != cursor or not start < end <= offset
                    or end - start > MAX_CHUNK or not isinstance(digest, str) or not HEX64.fullmatch(digest)):
                raise BackupError('BACKUP_UPLOAD_INVALID')
            if stream is None:
                if not path.is_file():
                    raise BackupError('BACKUP_UPLOAD_INVALID')
                stream = stack.enter_context(path.open('rb'))
            stream.seek(start)
            remaining, hasher = end - start, hashlib.sha256()
            while remaining:
                block = stream.read(min(1024 * 1024, remaining))
                if not block:
                    raise BackupError('BACKUP_UPLOAD_INVALID')
                hasher.update(block)
                remaining -= len(block)
            if hasher.hexdigest() != digest:
                raise BackupError('BACKUP_UPLOAD_INVALID')
            cursor = end
    if cursor != offset:
        raise BackupError('BACKUP_UPLOAD_INVALID')
    return metadata['legacy_prefix']


def diagnose_upload_integrity(projects: Path, jobs: Path, uploads: Path, artifacts: Path, auth: Path | None,
                              instance_id: str | None, recovery_id: str | None, confirm_offline: bool,
                              confirm_no_auth: bool = False, limit: int = 50, after: str | None = None) -> dict:
    if not confirm_offline:
        raise BackupError('OFFLINE_CONFIRMATION_REQUIRED')
    if auth is None and not confirm_no_auth:
        raise BackupError('BACKUP_AUTH_CONFIGURATION_UNCONFIRMED')
    if (type(limit) is not int or not 1 <= limit <= 200 or
            (after is not None and (not isinstance(after, str) or not HEX32.fullmatch(after)))):
        raise BackupError('DIAGNOSTIC_PAGE_INVALID')
    items = components(projects, jobs, uploads, artifacts, auth)
    verify_expected(items, instance_id, recovery_id, auth is not None, auth is None and confirm_no_auth)
    with ExitStack() as stack:
        def read_db(path):
            db = stack.enter_context(closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)))
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            return db
        project_db, upload_db = read_db(projects), read_db(uploads / 'uploads.sqlite')
        tables = {row[0] for row in upload_db.execute("SELECT name FROM sqlite_master WHERE type='table' AND "
                                                       "name IN ('upload_integrity','upload_integrity_segments')")}
        schema = 'current' if len(tables) == 2 else 'legacy' if not tables else 'incomplete'
        if schema == 'current':
            required = {'upload_integrity': {'upload_id', 'legacy_prefix'},
                        'upload_integrity_segments': {'upload_id', 'start_offset', 'end_offset', 'sha256'}}
            if any(not columns <= {row['name'] for row in upload_db.execute(f'PRAGMA table_info({table})')}
                   for table, columns in required.items()):
                schema = 'invalid'
        query = ('SELECT id, state, size, offset, digest, expires_at, unixepoch() AS now FROM uploads')
        rows = (upload_db.execute(query + ' ORDER BY id') if after is None else
                upload_db.execute(query + ' WHERE id>? ORDER BY id', (after,)))
        entries, next_after = [], None
        for row in rows:
            upload_id = row['id']
            if not isinstance(upload_id, str) or not HEX32.fullmatch(upload_id):
                raise BackupError('DIAGNOSTIC_UPLOAD_ID_INVALID')
            if row['state'] == 'DISCARDING' or project_db.execute(
                    'SELECT 1 FROM retiring_uploads WHERE upload_id=?', (upload_id,)).fetchone():
                continue
            if row['state'] == 'OPEN' and type(row['expires_at']) is int and row['expires_at'] <= row['now']:
                continue
            issues = []
            size, offset, state = row['size'], row['offset'], row['state']
            if (state not in ('OPEN', 'COMPLETE') or type(size) is not int or size <= 0
                    or type(offset) is not int or not 0 <= offset <= size
                    or type(row['expires_at']) is not int or not isinstance(row['digest'], str)
                    or not HEX64.fullmatch(row['digest']) or (state == 'COMPLETE' and offset != size)):
                issues.append('METADATA_INVALID')
            else:
                path = uploads / (upload_id + '.bin')
                try:
                    if _linked(path):
                        issues.append('FILE_INVALID')
                    elif not path.exists():
                        if offset or state == 'COMPLETE':
                            issues.append('FILE_MISSING')
                    elif not path.is_file():
                        issues.append('FILE_INVALID')
                    else:
                        length = path.stat().st_size
                        if length < offset:
                            issues.append('FILE_TRUNCATED')
                        elif length > size or (offset == size and length != size):
                            issues.append('FILE_OVERSIZED')
                        elif length > offset:
                            issues.append('UNCOMMITTED_SUFFIX')
                    if not any(reason in issues for reason in ('FILE_INVALID', 'FILE_MISSING', 'FILE_TRUNCATED', 'FILE_OVERSIZED')):
                        if state == 'OPEN':
                            if schema in ('incomplete', 'invalid'):
                                issues.append('EVIDENCE_SCHEMA_INCOMPLETE' if schema == 'incomplete' else 'EVIDENCE_SCHEMA_INVALID')
                            else:
                                try:
                                    unknown = _verify_upload_prefix(upload_db, path, upload_id, offset, schema == 'current')
                                    if unknown and offset < size:
                                        issues.append('LEGACY_PREFIX_UNVERIFIED')
                                except BackupError:
                                    issues.append('PREFIX_EVIDENCE_INVALID')
                        if offset == size and _digest(path) != (size, row['digest']):
                            issues.append('FULL_DIGEST_MISMATCH')
                except OSError:
                    issues.append('FILE_UNAVAILABLE')
            if not issues:
                continue
            if len(entries) == limit:
                next_after = entries[-1]['uploadId']
                break
            entry = {'uploadId': upload_id, 'issues': issues}
            if state in ('OPEN', 'COMPLETE'):
                entry['state'] = state
            if type(size) is int and size > 0 and type(offset) is int and 0 <= offset <= size:
                entry.update(size=size, offset=offset)
            entries.append(entry)
        verify_expected(items, instance_id, recovery_id, auth is not None, auth is None and confirm_no_auth)
    return {'status': 'review', 'integritySchema': schema, 'items': entries, 'nextAfter': next_after,
            'note': '只读跨库观察；跳过过期、放弃和回收中上传，不证明完整性或清理完成。'}


def _validate_relationships(data: Path, has_auth: bool, prefix_stats: dict | None = None) -> int:
    """Check usable uploads and account owners; pending cleanup may be partial."""
    with ExitStack() as stack:
        def open_db(path):
            db = stack.enter_context(closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro&immutable=1', uri=True, timeout=10)))
            db.row_factory = sqlite3.Row
            return db
        projects = open_db(data / 'projects.sqlite')
        uploads = open_db(data / 'uploads' / 'uploads.sqlite')
        jobs = open_db(data / 'jobs.sqlite')
        auth = open_db(data / 'auth.sqlite') if has_auth else None
        if prefix_stats is not None:
            prefix_stats.update(unverifiedPrefixUploads=0, unverifiedPrefixBytes=0)
        tables = {row[0] for row in uploads.execute("SELECT name FROM sqlite_master WHERE type='table' AND "
                                                    "name IN ('upload_integrity','upload_integrity_segments')")}
        if len(tables) == 1:
            raise BackupError('BACKUP_UPLOAD_INVALID')
        has_integrity = len(tables) == 2
        if jobs.execute("SELECT 1 FROM jobs j WHERE j.state='RUNNING' AND (j.token IS NULL OR NOT EXISTS "
                        "(SELECT 1 FROM job_executions e WHERE e.job_id=j.id AND e.token=j.token AND e.stopped_at IS NULL)) LIMIT 1").fetchone():
            raise BackupError('BACKUP_EXECUTION_UNVERIFIABLE')
        if jobs.execute('SELECT 1 FROM job_executions e LEFT JOIN jobs j ON j.id=e.job_id '
                        'WHERE e.stopped_at IS NULL AND j.id IS NULL LIMIT 1').fetchone():
            raise BackupError('BACKUP_EXECUTION_UNVERIFIABLE')
        unconfirmed = jobs.execute('SELECT count(*) FROM job_executions WHERE stopped_at IS NULL').fetchone()[0]
        checked_uploads = set()
        for row in projects.execute("SELECT upload_id, owner_id FROM projects WHERE lifecycle_state='ACTIVE'"):
            upload_id = row['upload_id']
            if upload_id is None:
                continue
            if not isinstance(upload_id, str) or not HEX32.fullmatch(upload_id):
                raise BackupError('BACKUP_RELATION_INVALID')
            upload = uploads.execute('SELECT state, owner_id, size, offset, digest FROM uploads WHERE id=?', (upload_id,)).fetchone()
            retired = projects.execute('SELECT 1 FROM retiring_uploads WHERE upload_id=?', (upload_id,)).fetchone()
            source = data / 'uploads' / (upload_id + '.bin')
            if (upload is None or upload['state'] != 'COMPLETE' or upload['owner_id'] != row['owner_id']
                    or retired is not None or _linked(source) or not source.is_file()):
                raise BackupError('BACKUP_RELATION_INVALID')
            if upload_id not in checked_uploads:
                size, digest = _digest(source)
                if (type(upload['size']) is not int or upload['size'] <= 0 or upload['offset'] != upload['size']
                        or not isinstance(upload['digest'], str) or not HEX64.fullmatch(upload['digest'])
                        or size != upload['size'] or digest != upload['digest']):
                    raise BackupError('BACKUP_RELATION_INVALID')
                checked_uploads.add(upload_id)
        # Uploads can be used before a project exists. Retiring uploads and
        # expired sessions may already have lost their files during cleanup.
        for upload in uploads.execute('SELECT id, state, size, offset, digest, expires_at, '
                                      'unixepoch() AS now FROM uploads'):
            upload_id = upload['id']
            if not isinstance(upload_id, str) or not HEX32.fullmatch(upload_id):
                raise BackupError('BACKUP_UPLOAD_INVALID')
            if upload['state'] not in ('OPEN', 'COMPLETE', 'DISCARDING'):
                raise BackupError('BACKUP_UPLOAD_INVALID')
            if upload['state'] == 'DISCARDING':
                continue
            if projects.execute('SELECT 1 FROM retiring_uploads WHERE upload_id=?', (upload_id,)).fetchone():
                continue
            if upload['state'] == 'OPEN' and type(upload['expires_at']) is int and upload['expires_at'] <= upload['now']:
                continue
            size, offset, digest = upload['size'], upload['offset'], upload['digest']
            if (type(size) is not int or size <= 0 or type(offset) is not int or not 0 <= offset <= size
                    or not isinstance(digest, str) or not HEX64.fullmatch(digest)
                    or type(upload['expires_at']) is not int):
                raise BackupError('BACKUP_UPLOAD_INVALID')
            path = data / 'uploads' / (upload_id + '.bin')
            if _linked(path):
                raise BackupError('BACKUP_UPLOAD_INVALID')
            if upload['state'] == 'COMPLETE':
                if offset != size or not path.is_file():
                    raise BackupError('BACKUP_UPLOAD_INVALID')
                if upload_id not in checked_uploads and _digest(path) != (size, digest):
                    raise BackupError('BACKUP_UPLOAD_INVALID')
            else:
                if not path.exists():
                    if offset != 0:
                        raise BackupError('BACKUP_UPLOAD_INVALID')
                elif not path.is_file():
                    raise BackupError('BACKUP_UPLOAD_INVALID')
                length = path.stat().st_size if path.exists() else 0
                # A process can die after fsync and before committing the new
                # offset. The next append truncates this uncommitted suffix.
                if length < offset or length > size or (offset == size and length != size):
                    raise BackupError('BACKUP_UPLOAD_INVALID')
                if offset == size and _digest(path) != (size, digest):
                    raise BackupError('BACKUP_UPLOAD_INVALID')
                unknown = _verify_upload_prefix(uploads, path, upload_id, offset, has_integrity)
                # A complete, still-open upload is independently verified by
                # its full-file digest above, including any legacy prefix.
                if offset == size:
                    unknown = 0
                if prefix_stats is not None and unknown:
                    prefix_stats['unverifiedPrefixUploads'] += 1
                    prefix_stats['unverifiedPrefixBytes'] += unknown
        for db, table in ((projects, 'projects'), (jobs, 'jobs'), (uploads, 'uploads')):
            for row in db.execute(f'SELECT DISTINCT owner_id FROM {table} WHERE owner_id IS NOT NULL'):
                if auth is None or auth.execute('SELECT 1 FROM accounts WHERE id=?', (row['owner_id'],)).fetchone() is None:
                    raise BackupError('BACKUP_ACCOUNT_RELATION_INVALID')
        _validate_job_ownership(jobs, projects, uploads)
        return unconfirmed


def _snapshot_db(source: Path, target: Path) -> None:
    if _linked(source) or not source.is_file():
        raise BackupError('BACKUP_DATABASE_INVALID')
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open('xb'):
        pass
    stalled_since = None
    def progress(status, remaining, total):
        nonlocal stalled_since
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            stalled_since = stalled_since or time.monotonic()
            if time.monotonic() - stalled_since >= SNAPSHOT_BUSY_TIMEOUT_SECONDS:
                raise BackupError('BACKUP_DATABASE_BUSY')
        else:
            stalled_since = None

    with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.25)) as src, \
         closing(sqlite3.connect(target, timeout=0.25)) as dst:
        # sqlite3_backup retries busy databases indefinitely unless the progress
        # callback stops it. Reset the deadline whenever copying makes progress.
        src.backup(dst, pages=256, progress=progress, sleep=0.05)
        dst.execute('PRAGMA journal_mode=DELETE')
    _check_database(target)


def _check_separation(target: Path, dbs: list[Path], dirs: list[Path]) -> None:
    dest = target.resolve()
    for source in dbs:
        resolved = source.resolve()
        if dest == resolved or dest in resolved.parents:
            raise BackupError('BACKUP_PATH_CONFLICT')
    for source in dirs:
        resolved = source.resolve()
        if dest == resolved or dest in resolved.parents or resolved in dest.parents:
            raise BackupError('BACKUP_PATH_CONFLICT')


def create_backup(target: Path, projects: Path, jobs: Path, uploads: Path, artifacts: Path,
                  auth: Path | None, instance_id: str | None, recovery_id: str | None,
                  confirm_offline: bool, confirm_no_auth: bool = False) -> dict:
    if not confirm_offline:
        raise BackupError('OFFLINE_CONFIRMATION_REQUIRED')
    if auth is None and not confirm_no_auth:
        raise BackupError('BACKUP_AUTH_CONFIGURATION_UNCONFIRMED')
    if not target.parent.is_dir() or target.exists() or target.is_symlink():
        raise BackupError('BACKUP_DESTINATION_INVALID')
    _check_incomplete([('backup_parent', 'dir', target.parent)])
    source_items = components(projects, jobs, uploads, artifacts, auth)
    verify_expected(source_items, instance_id, recovery_id, auth is not None, auth is None and confirm_no_auth)
    dbs = [('projects.sqlite', projects), ('jobs.sqlite', jobs), ('uploads/uploads.sqlite', uploads / 'uploads.sqlite')]
    if auth is not None:
        dbs.append(('auth.sqlite', auth))
    _check_separation(target, [path for _, path in dbs], [uploads, artifacts])
    for _, path in dbs:
        if _linked(path) or not path.is_file():
            raise BackupError('BACKUP_DATABASE_INVALID')
    # Reserved write locks on all source databases prevent concurrent DB writes;
    # the operator must independently stop writers that can change files directly.
    with ExitStack() as stack:
        for _, path in sorted(dbs, key=lambda item: str(item[1].resolve()).casefold()):
            connection = stack.enter_context(closing(sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, timeout=1)))
            try:
                connection.execute('BEGIN IMMEDIATE')
            except sqlite3.OperationalError:
                raise BackupError('BACKUP_DATABASE_BUSY') from None
        verify_expected(source_items, instance_id, recovery_id, auth is not None, auth is None and confirm_no_auth)
        exclude = {'uploads.sqlite', 'uploads.sqlite-wal', 'uploads.sqlite-shm', 'uploads.sqlite-journal'}
        upload_dirs, upload_files = _tree(uploads, 'uploads', exclude)
        artifact_dirs, artifact_files = _tree(artifacts, 'artifacts')
        target.mkdir(mode=0o700)
        (target / BACKUP_SENTINEL).write_text('incomplete', encoding='ascii')
        data = target / 'data'
        data.mkdir(mode=0o700)
        for name in sorted(upload_dirs + artifact_dirs):
            (data / Path(*_safe_relative(name).parts)).mkdir(parents=True, exist_ok=True)
        for name, source in dbs:
            _snapshot_db(source, data / Path(*_safe_relative(name).parts))
        for root, prefix, entries in ((uploads, 'uploads', upload_files), (artifacts, 'artifacts', artifact_files)):
            for name, info in entries.items():
                rel = PurePosixPath(name).relative_to(prefix)
                _copy_file(root / Path(*rel.parts), data / Path(*_safe_relative(name).parts), info)
        if _tree(uploads, 'uploads', exclude) != (upload_dirs, upload_files) or _tree(artifacts, 'artifacts') != (artifact_dirs, artifact_files):
            raise BackupError('BACKUP_SOURCE_CHANGED')
        verify_expected(source_items, instance_id, recovery_id, auth is not None, auth is None and confirm_no_auth)
        verify_expected(components(data / 'projects.sqlite', data / 'jobs.sqlite', data / 'uploads', data / 'artifacts',
                                   data / 'auth.sqlite' if auth is not None else None), instance_id, recovery_id,
                        auth is not None, auth is None and confirm_no_auth)
        prefix_stats = {}
        unconfirmed = _validate_relationships(data, auth is not None, prefix_stats)
        all_dirs, all_files = _tree(data, 'data')
        # Manifest paths are relative to the data directory.
        directories = sorted(name.removeprefix('data/') for name in all_dirs if name != 'data')
        files = []
        for name, record in sorted(all_files.items()):
            files.append({**record, 'path': name.removeprefix('data/')})
        manifest = {'format': FORMAT, 'backupId': uuid.uuid4().hex, 'instanceId': instance_id,
                    'createdAt': int(time.time()), 'sourceRecoveryId': recovery_id or None,
                    'hasAuth': auth is not None, 'unconfirmedExecutions': unconfirmed,
                    'directories': directories, 'files': files}
        encoded = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
        if len(encoded) > MAX_MANIFEST_BYTES:
            raise BackupError('BACKUP_TOO_MANY_ENTRIES')
        with (target / 'manifest.json').open('xb') as out:
            out.write(encoded)
            out.flush()
            os.fsync(out.fileno())
        (target / BACKUP_SENTINEL).unlink()
    return {'backupId': manifest['backupId'], 'instanceId': instance_id,
            'manifestSha256': hashlib.sha256(encoded).hexdigest(), 'fileCount': len(files),
            'hasAuth': manifest['hasAuth'], 'sourceRecoveryId': manifest['sourceRecoveryId'],
            'unconfirmedExecutions': unconfirmed, **prefix_stats}


def _inspect_backup_integrity(target: Path, backup_id: str, manifest_sha256: str, instance_id: str) -> dict:
    if not isinstance(backup_id, str) or not HEX32.fullmatch(backup_id):
        raise BackupError('BACKUP_EXPECTED_ID_REQUIRED')
    if not isinstance(instance_id, str) or not HEX32.fullmatch(instance_id):
        raise BackupError('INSTANCE_EXPECTED_ID_REQUIRED')
    if not isinstance(manifest_sha256, str) or not HEX64.fullmatch(manifest_sha256):
        raise BackupError('BACKUP_EXPECTED_DIGEST_REQUIRED')
    if _linked(target) or not target.is_dir():
        raise BackupError('BACKUP_DIRECTORY_INVALID')
    if (target / BACKUP_SENTINEL).exists() or (target / BACKUP_SENTINEL).is_symlink():
        raise BackupError('BACKUP_INCOMPLETE')
    if {entry.name for entry in target.iterdir()} != {'manifest.json', 'data'}:
        raise BackupError('BACKUP_CONTENT_MISMATCH')
    manifest_path = target / 'manifest.json'
    if _linked(manifest_path) or not manifest_path.is_file() or manifest_path.stat().st_size > MAX_MANIFEST_BYTES:
        raise BackupError('BACKUP_MANIFEST_INVALID')
    encoded = manifest_path.read_bytes()
    if hashlib.sha256(encoded).hexdigest() != manifest_sha256:
        raise BackupError('BACKUP_MANIFEST_MISMATCH')
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate field')
            result[key] = value
        return result
    try:
        manifest = json.loads(encoded.decode('utf-8'), object_pairs_hook=unique)
    except (UnicodeError, ValueError):
        raise BackupError('BACKUP_MANIFEST_INVALID') from None
    keys = {'format', 'backupId', 'instanceId', 'createdAt', 'sourceRecoveryId', 'hasAuth', 'unconfirmedExecutions', 'directories', 'files'}
    if (not isinstance(manifest, dict) or set(manifest) != keys or manifest['format'] != FORMAT
            or manifest['backupId'] != backup_id or manifest['instanceId'] != instance_id
            or type(manifest['createdAt']) is not int or manifest['createdAt'] <= 0
            or type(manifest['hasAuth']) is not bool
            or type(manifest['unconfirmedExecutions']) is not int or manifest['unconfirmedExecutions'] < 0
            or (manifest['sourceRecoveryId'] is not None and
                (not isinstance(manifest['sourceRecoveryId'], str) or not HEX32.fullmatch(manifest['sourceRecoveryId'])))
            or not isinstance(manifest['directories'], list) or not isinstance(manifest['files'], list)
            or len(manifest['directories']) + len(manifest['files']) > MAX_ENTRIES):
        raise BackupError('BACKUP_MANIFEST_INVALID')
    directories = manifest['directories']
    if not all(isinstance(name, str) for name in directories) or len(set(directories)) != len(directories):
        raise BackupError('BACKUP_MANIFEST_INVALID')
    files = {}
    for record in manifest['files']:
        if (not isinstance(record, dict) or set(record) != {'path', 'size', 'sha256'}
                or not isinstance(record['path'], str) or type(record['size']) is not int or record['size'] < 0
                or not isinstance(record['sha256'], str) or not HEX64.fullmatch(record['sha256'])
                or record['path'] in files):
            raise BackupError('BACKUP_MANIFEST_INVALID')
        files[record['path']] = record
    for name in directories:
        if _safe_relative(name).parts[0] not in {'uploads', 'artifacts'}:
            raise BackupError('BACKUP_PATH_INVALID')
    for name in files:
        path = _safe_relative(name)
        if path.parts[0] not in {'uploads', 'artifacts'} and name not in {'projects.sqlite', 'jobs.sqlite', 'auth.sqlite'}:
            raise BackupError('BACKUP_PATH_INVALID')
    required = {'projects.sqlite', 'jobs.sqlite', 'uploads/uploads.sqlite',
                'uploads/' + MARKER, 'artifacts/' + MARKER}
    if manifest['hasAuth']:
        required.add('auth.sqlite')
    if not required <= set(files) or ('auth.sqlite' in files) != manifest['hasAuth']:
        raise BackupError('BACKUP_MANIFEST_INVALID')
    if not {'uploads', 'artifacts'} <= set(directories):
        raise BackupError('BACKUP_MANIFEST_INVALID')
    if any(name in files for name in ('uploads/uploads.sqlite-wal', 'uploads/uploads.sqlite-shm',
                                      'uploads/uploads.sqlite-journal')):
        raise BackupError('BACKUP_MANIFEST_INVALID')
    all_dirs, all_files = _tree(target / 'data', 'data')
    actual_dirs = {name.removeprefix('data/') for name in all_dirs if name != 'data'}
    actual_files = {name.removeprefix('data/'): {**record, 'path': name.removeprefix('data/')}
                    for name, record in all_files.items()}
    if set(directories) != actual_dirs or files != actual_files:
        raise BackupError('BACKUP_CONTENT_MISMATCH')
    data = target / 'data'
    items = components(data / 'projects.sqlite', data / 'jobs.sqlite', data / 'uploads', data / 'artifacts',
                       data / 'auth.sqlite' if manifest['hasAuth'] else None)
    verify_expected(items, instance_id, manifest['sourceRecoveryId'], manifest['hasAuth'], not manifest['hasAuth'])
    for path in (data / 'projects.sqlite', data / 'jobs.sqlite', data / 'uploads' / 'uploads.sqlite',
                 *([data / 'auth.sqlite'] if manifest['hasAuth'] else [])):
        _check_database(path)
    return manifest


def inspect_backup(target: Path, backup_id: str, manifest_sha256: str, instance_id: str,
                   prefix_stats: dict | None = None) -> dict:
    manifest = _inspect_backup_integrity(target, backup_id, manifest_sha256, instance_id)
    data = target / 'data'
    if _validate_relationships(data, manifest['hasAuth'], prefix_stats) != manifest['unconfirmedExecutions']:
        raise BackupError('BACKUP_CONTENT_MISMATCH')
    return manifest


def diagnose_backup_job_ownership(target: Path, backup_id: str, manifest_sha256: str, instance_id: str,
                                  confirm_offline: bool, limit: int = 50, after: str | None = None) -> dict:
    if not confirm_offline:
        raise BackupError('OFFLINE_CONFIRMATION_REQUIRED')
    _inspect_backup_integrity(target, backup_id, manifest_sha256, instance_id)
    data = target / 'data'
    report = _diagnostic_page(data / 'projects.sqlite', data / 'jobs.sqlite', data / 'uploads', limit, after)
    _inspect_backup_integrity(target, backup_id, manifest_sha256, instance_id)
    report['note'] = '只读观察，不代表备份关系核验通过、可安全恢复或任务可用。'
    return report


def _stamp_recovery(items: list[tuple[str, str, Path]], backup_id: str, has_auth: bool) -> None:
    for role, kind, path in items:
        if kind == 'db':
            with closing(sqlite3.connect(path, timeout=10)) as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS cutflow_recovery_identity '
                           '(singleton INTEGER PRIMARY KEY CHECK(singleton=1), recovery_id TEXT NOT NULL, '
                           'role TEXT NOT NULL, version INTEGER NOT NULL, requires_auth INTEGER)')
                columns = {row[1] for row in db.execute('PRAGMA table_info(cutflow_recovery_identity)')}
                if 'requires_auth' not in columns:
                    db.execute('ALTER TABLE cutflow_recovery_identity ADD COLUMN requires_auth INTEGER')
                db.execute('DELETE FROM cutflow_recovery_identity')
                db.execute('INSERT INTO cutflow_recovery_identity (singleton, recovery_id, role, version, requires_auth) '
                           'VALUES (1, ?, ?, 2, ?)', (backup_id, role, int(has_auth)))
                db.commit()
        else:
            marker = path / RECOVERY_MARKER
            if _linked(marker):
                raise BackupError('BACKUP_LINK_REFUSED')
            temp = path / ('.cutflow-recovery-' + uuid.uuid4().hex + '.tmp')
            encoded = json.dumps({'recoveryId': backup_id, 'role': role, 'version': 2,
                                  'requiresAuth': has_auth}, separators=(',', ':')).encode('utf-8')
            with temp.open('xb') as out:
                out.write(encoded)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp, marker)


def _validate_restore_barriers(destination: Path, has_auth: bool) -> None:
    with closing(sqlite3.connect((destination / 'jobs.sqlite').resolve().as_uri() + '?mode=ro&immutable=1',
                                 uri=True, timeout=10)) as db:
        if db.execute("SELECT 1 FROM jobs WHERE state IN ('QUEUED','RUNNING') LIMIT 1").fetchone():
            raise BackupError('RESTORE_PENDING_TASKS')
    if has_auth:
        with closing(sqlite3.connect((destination / 'auth.sqlite').resolve().as_uri() + '?mode=ro&immutable=1',
                                     uri=True, timeout=10)) as db:
            if (db.execute('SELECT 1 FROM sessions WHERE revoked_at IS NULL LIMIT 1').fetchone() or
                    db.execute('SELECT 1 FROM invitations WHERE used_at IS NULL LIMIT 1').fetchone()):
                raise BackupError('RESTORE_CREDENTIALS_ACTIVE')


def restore_backup(backup: Path, destination: Path, backup_id: str, manifest_sha256: str,
                   instance_id: str, confirm: bool, confirm_no_auth: bool = False) -> dict:
    if not confirm:
        raise BackupError('RESTORE_CONFIRMATION_REQUIRED')
    if not destination.parent.is_dir() or destination.exists() or destination.is_symlink():
        raise BackupError('RESTORE_DESTINATION_INVALID')
    _check_incomplete([('restore_parent', 'dir', destination.parent)])
    _check_separation(destination, [], [backup])
    manifest = inspect_backup(backup, backup_id, manifest_sha256, instance_id)
    if not manifest['hasAuth'] and not confirm_no_auth:
        raise BackupError('RESTORE_AUTH_CONFIGURATION_UNCONFIRMED')
    recovery_id = uuid.uuid4().hex
    destination.mkdir(mode=0o700)
    sentinel = destination / RESTORE_SENTINEL
    with sentinel.open('xb') as out:
        out.write(b'incomplete')
        out.flush()
        os.fsync(out.fileno())
    for name in sorted(manifest['directories']):
        (destination / Path(*_safe_relative(name).parts)).mkdir(parents=True, exist_ok=True)
    for record in manifest['files']:
        relative = Path(*_safe_relative(record['path']).parts)
        _copy_file(backup / 'data' / relative, destination / relative, record)
    # Re-check the archive after copying; a changed archive cannot produce a completed restore.
    inspect_backup(backup, backup_id, manifest_sha256, instance_id)
    copied_dirs, copied_files = _tree(destination, 'data', {RESTORE_SENTINEL})
    if ({name.removeprefix('data/') for name in copied_dirs if name != 'data'} != set(manifest['directories']) or
            {name.removeprefix('data/'): {**item, 'path': name.removeprefix('data/')}
             for name, item in copied_files.items()} != {item['path']: item for item in manifest['files']}):
        raise BackupError('RESTORE_CONTENT_MISMATCH')
    items = components(destination / 'projects.sqlite', destination / 'jobs.sqlite', destination / 'uploads',
                       destination / 'artifacts', destination / 'auth.sqlite' if manifest['hasAuth'] else None)
    original_identity, original_recovery = _verify_values(items, allow_incomplete=True)
    if original_identity != instance_id or original_recovery != manifest['sourceRecoveryId']:
        raise BackupError('RESTORE_CONTENT_MISMATCH')
    # Old task payloads may contain absolute paths into the original instance.
    # Cancel pending work without confirming any unacknowledged execution.
    jobs = LocalJobs(destination / 'jobs.sqlite')
    with jobs.connect() as db:
        pending = [row['id'] for row in db.execute("SELECT id FROM jobs WHERE state IN ('QUEUED','RUNNING')").fetchall()]
    cancelled = sum(1 for job_id in pending if jobs.cancel(job_id))
    revoked_sessions = invalidated_invitations = 0
    if manifest['hasAuth']:
        with closing(sqlite3.connect(destination / 'auth.sqlite', timeout=10)) as db:
            db.execute('BEGIN IMMEDIATE')
            revoked_sessions = db.execute('UPDATE sessions SET revoked_at=unixepoch() WHERE revoked_at IS NULL').rowcount
            invalidated_invitations = db.execute('UPDATE invitations SET used_at=unixepoch() WHERE used_at IS NULL').rowcount
            db.execute("INSERT INTO auth_audit_events (event, account_id, quantity) VALUES ('restore_sessions_revoked', NULL, ?)",
                       (revoked_sessions,))
            db.execute("INSERT INTO auth_audit_events (event, account_id, quantity) VALUES ('restore_invitations_invalidated', NULL, ?)",
                       (invalidated_invitations,))
            db.commit()
    _validate_restore_barriers(destination, manifest['hasAuth'])
    _stamp_recovery(items, recovery_id, manifest['hasAuth'])
    actual, recovery, auth_policy = _verify_details(items, allow_incomplete=True)
    if actual != instance_id or recovery != recovery_id or auth_policy is not manifest['hasAuth']:
        raise BackupError('RESTORE_CONTENT_MISMATCH')
    for _, kind, path in items:
        if kind == 'db':
            _check_database(path)
    prefix_stats = {}
    if _validate_relationships(destination, manifest['hasAuth'], prefix_stats) != manifest['unconfirmedExecutions']:
        raise BackupError('RESTORE_CONTENT_MISMATCH')
    dirs, records = _tree(destination, 'data', {RESTORE_SENTINEL})
    allowed_root_files = {'data/projects.sqlite', 'data/jobs.sqlite'} | ({'data/auth.sqlite'} if manifest['hasAuth'] else set())
    if any('/' not in name.removeprefix('data/') and name not in allowed_root_files for name in records):
        raise BackupError('RESTORE_CONTENT_MISMATCH')
    if any('data/uploads/uploads.sqlite' + suffix in records for suffix in ('-wal', '-shm', '-journal')):
        raise BackupError('RESTORE_CONTENT_MISMATCH')
    restored_manifest = {'format': RESTORED_FORMAT, 'backupId': backup_id, 'instanceId': instance_id,
                         'recoveryId': recovery_id, 'sourceManifestSha256': manifest_sha256, 'hasAuth': manifest['hasAuth'],
                         'directories': sorted(name.removeprefix('data/') for name in dirs if name != 'data'),
                         'files': [{**record, 'path': name.removeprefix('data/')}
                                   for name, record in sorted(records.items())]}
    encoded = json.dumps(restored_manifest, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    if len(encoded) > MAX_MANIFEST_BYTES:
        raise BackupError('BACKUP_TOO_MANY_ENTRIES')
    with (destination / RESTORED_MANIFEST).open('xb') as out:
        out.write(encoded)
        out.flush()
        os.fsync(out.fileno())
    with sentinel.open('wb') as out:
        out.write(b'awaiting-verification')
        out.flush()
        os.fsync(out.fileno())
    return {'backupId': backup_id, 'instanceId': instance_id, 'recoveryId': recovery_id,
            'cancelledPendingJobs': cancelled, 'revokedSessions': revoked_sessions,
            'invalidatedInvitations': invalidated_invitations, 'hasAuth': manifest['hasAuth'],
            'unconfirmedExecutions': manifest['unconfirmedExecutions'],
            'restoredManifestSha256': hashlib.sha256(encoded).hexdigest(), 'status': 'awaiting_verification', **prefix_stats}


def _inspect_restored_integrity(destination: Path, backup_id: str, instance_id: str, recovery_id: str,
                                restored_sha256: str, confirm_offline: bool) -> tuple[dict, bool]:
    if not confirm_offline:
        raise BackupError('OFFLINE_CONFIRMATION_REQUIRED')
    if not isinstance(backup_id, str) or not HEX32.fullmatch(backup_id):
        raise BackupError('BACKUP_EXPECTED_ID_REQUIRED')
    if not isinstance(instance_id, str) or not HEX32.fullmatch(instance_id):
        raise BackupError('INSTANCE_EXPECTED_ID_REQUIRED')
    if not isinstance(recovery_id, str) or not HEX32.fullmatch(recovery_id):
        raise BackupError('INSTANCE_RECOVERY_ID_REQUIRED')
    if not isinstance(restored_sha256, str) or not HEX64.fullmatch(restored_sha256):
        raise BackupError('RESTORE_EXPECTED_DIGEST_REQUIRED')
    if _linked(destination) or not destination.is_dir():
        raise BackupError('RESTORE_DESTINATION_INVALID')
    _check_incomplete([('restore_parent', 'dir', destination.parent)])
    sentinel = destination / RESTORE_SENTINEL
    pending = sentinel.exists() or sentinel.is_symlink()
    if pending:
        if _linked(sentinel) or not sentinel.is_file() or sentinel.stat().st_size > 64 or sentinel.read_bytes() != b'awaiting-verification':
            raise BackupError('INSTANCE_RESTORE_INCOMPLETE')
    path = destination / RESTORED_MANIFEST
    if _linked(path) or not path.is_file() or path.stat().st_size > MAX_MANIFEST_BYTES:
        raise BackupError('RESTORE_MANIFEST_INVALID')
    encoded = path.read_bytes()
    if hashlib.sha256(encoded).hexdigest() != restored_sha256:
        raise BackupError('RESTORE_MANIFEST_MISMATCH')
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate field')
            result[key] = value
        return result
    try:
        manifest = json.loads(encoded.decode('utf-8'), object_pairs_hook=unique)
    except (UnicodeError, ValueError):
        raise BackupError('RESTORE_MANIFEST_INVALID') from None
    keys = {'format', 'backupId', 'instanceId', 'recoveryId', 'sourceManifestSha256', 'hasAuth', 'directories', 'files'}
    if (not isinstance(manifest, dict) or set(manifest) != keys or manifest['format'] != RESTORED_FORMAT
            or manifest['backupId'] != backup_id or manifest['instanceId'] != instance_id or manifest['recoveryId'] != recovery_id
            or not isinstance(manifest['sourceManifestSha256'], str) or not HEX64.fullmatch(manifest['sourceManifestSha256'])
            or type(manifest['hasAuth']) is not bool or not isinstance(manifest['directories'], list)
            or not isinstance(manifest['files'], list) or len(manifest['directories']) + len(manifest['files']) > MAX_ENTRIES):
        raise BackupError('RESTORE_MANIFEST_INVALID')
    dirs = manifest['directories']
    if not all(isinstance(name, str) for name in dirs) or len(set(dirs)) != len(dirs):
        raise BackupError('RESTORE_MANIFEST_INVALID')
    files = {}
    for record in manifest['files']:
        if (not isinstance(record, dict) or set(record) != {'path', 'size', 'sha256'}
                or not isinstance(record['path'], str) or type(record['size']) is not int or record['size'] < 0
                or not isinstance(record['sha256'], str) or not HEX64.fullmatch(record['sha256'])
                or record['path'] in files):
            raise BackupError('RESTORE_MANIFEST_INVALID')
        files[record['path']] = record
    for name in dirs:
        if _safe_relative(name).parts[0] not in {'uploads', 'artifacts'}:
            raise BackupError('BACKUP_PATH_INVALID')
    for name in files:
        relative = _safe_relative(name)
        if relative.parts[0] not in {'uploads', 'artifacts'} and name not in {'projects.sqlite', 'jobs.sqlite', 'auth.sqlite'}:
            raise BackupError('BACKUP_PATH_INVALID')
    required = {'projects.sqlite', 'jobs.sqlite', 'uploads/uploads.sqlite', 'uploads/' + MARKER,
                'artifacts/' + MARKER, 'uploads/' + RECOVERY_MARKER, 'artifacts/' + RECOVERY_MARKER}
    if manifest['hasAuth']:
        required.add('auth.sqlite')
    if not required <= set(files) or ('auth.sqlite' in files) != manifest['hasAuth'] or not {'uploads', 'artifacts'} <= set(dirs):
        raise BackupError('RESTORE_MANIFEST_INVALID')
    actual_dirs, actual_files = _tree(destination, 'data', {RESTORED_MANIFEST, RESTORE_SENTINEL})
    if ({name.removeprefix('data/') for name in actual_dirs if name != 'data'} != set(dirs) or
            {name.removeprefix('data/'): {**record, 'path': name.removeprefix('data/')}
             for name, record in actual_files.items()} != files):
        raise BackupError('RESTORE_CONTENT_MISMATCH')
    items = components(destination / 'projects.sqlite', destination / 'jobs.sqlite', destination / 'uploads',
                       destination / 'artifacts', destination / 'auth.sqlite' if manifest['hasAuth'] else None)
    actual_identity, actual_recovery, auth_policy = _verify_details(items, allow_incomplete=True)
    if (actual_identity != instance_id or actual_recovery != recovery_id
            or (auth_policy is not None and auth_policy is not manifest['hasAuth'])):
        raise BackupError('INSTANCE_RECOVERY_MISMATCH')
    for _, kind, db_path in items:
        if kind == 'db':
            _check_database(db_path)
    return manifest, pending


def verify_restored(destination: Path, backup_id: str, instance_id: str, recovery_id: str, restored_sha256: str,
                    confirm_offline: bool) -> dict:
    manifest, pending = _inspect_restored_integrity(destination, backup_id, instance_id, recovery_id,
                                                     restored_sha256, confirm_offline)
    prefix_stats = {}
    _validate_relationships(destination, manifest['hasAuth'], prefix_stats)
    _validate_restore_barriers(destination, manifest['hasAuth'])
    if pending:
        (destination / RESTORE_SENTINEL).unlink()
    return {'status': 'verified', 'backupId': backup_id, 'instanceId': instance_id,
            'recoveryId': recovery_id, 'hasAuth': manifest['hasAuth'], 'fileCount': len(manifest['files']), **prefix_stats}


def diagnose_restored_job_ownership(destination: Path, backup_id: str, instance_id: str, recovery_id: str,
                                    restored_sha256: str, confirm_offline: bool, limit: int = 50,
                                    after: str | None = None) -> dict:
    _, pending = _inspect_restored_integrity(destination, backup_id, instance_id, recovery_id,
                                            restored_sha256, confirm_offline)
    if not pending:
        raise BackupError('INSTANCE_RESTORE_NOT_LOCKED')
    report = _diagnostic_page(destination / 'projects.sqlite', destination / 'jobs.sqlite',
                              destination / 'uploads', limit, after)
    _, pending = _inspect_restored_integrity(destination, backup_id, instance_id, recovery_id,
                                            restored_sha256, confirm_offline)
    if not pending:
        raise BackupError('INSTANCE_RESTORE_NOT_LOCKED')
    report['note'] = '只读观察，恢复目录仍须保持锁定；诊断不代表核验通过或任务可用。'
    return report


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='strict')
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    create = commands.add_parser('create', help='Create a new backup after all writers have stopped')
    create.add_argument('destination', type=Path)
    create.add_argument('--projects', type=Path, required=True)
    create.add_argument('--jobs', type=Path, required=True)
    create.add_argument('--uploads', type=Path, required=True)
    create.add_argument('--artifacts', type=Path, required=True)
    create.add_argument('--auth', type=Path)
    create.add_argument('--instance-id', default=os.getenv('CUTFLOW_INSTANCE_ID'))
    create.add_argument('--recovery-id', default=os.getenv('CUTFLOW_RECOVERY_ID'))
    create.add_argument('--confirm-offline', action='store_true')
    create.add_argument('--confirm-no-auth', action='store_true', help='Confirm the source instance does not use an auth database')
    diagnose = commands.add_parser('diagnose-job-ownership', help='Inspect task ownership references offline without changing data')
    diagnose.add_argument('--projects', type=Path, required=True)
    diagnose.add_argument('--jobs', type=Path, required=True)
    diagnose.add_argument('--uploads', type=Path, required=True)
    diagnose.add_argument('--artifacts', type=Path, required=True)
    diagnose.add_argument('--auth', type=Path)
    diagnose.add_argument('--instance-id', default=os.getenv('CUTFLOW_INSTANCE_ID'))
    diagnose.add_argument('--recovery-id', default=os.getenv('CUTFLOW_RECOVERY_ID'))
    diagnose.add_argument('--confirm-offline', action='store_true')
    diagnose.add_argument('--confirm-no-auth', action='store_true')
    diagnose.add_argument('--limit', type=int, default=50)
    diagnose.add_argument('--after')
    upload_diagnose = commands.add_parser('diagnose-upload-integrity', help='Inspect upload data offline without changing it')
    upload_diagnose.add_argument('--projects', type=Path, required=True)
    upload_diagnose.add_argument('--jobs', type=Path, required=True)
    upload_diagnose.add_argument('--uploads', type=Path, required=True)
    upload_diagnose.add_argument('--artifacts', type=Path, required=True)
    upload_diagnose.add_argument('--auth', type=Path)
    upload_diagnose.add_argument('--instance-id', default=os.getenv('CUTFLOW_INSTANCE_ID'))
    upload_diagnose.add_argument('--recovery-id', default=os.getenv('CUTFLOW_RECOVERY_ID'))
    upload_diagnose.add_argument('--confirm-offline', action='store_true')
    upload_diagnose.add_argument('--confirm-no-auth', action='store_true')
    upload_diagnose.add_argument('--limit', type=int, default=50)
    upload_diagnose.add_argument('--after')
    archived_diagnose = commands.add_parser('diagnose-backup-job-ownership',
                                            help='Inspect job references in an existing backup without restoring it')
    archived_diagnose.add_argument('backup', type=Path)
    archived_diagnose.add_argument('--backup-id', required=True)
    archived_diagnose.add_argument('--manifest-sha256', required=True)
    archived_diagnose.add_argument('--instance-id', default=os.getenv('CUTFLOW_INSTANCE_ID'))
    archived_diagnose.add_argument('--confirm-offline', action='store_true')
    archived_diagnose.add_argument('--limit', type=int, default=50)
    archived_diagnose.add_argument('--after')
    for action in ('verify', 'restore'):
        sub = commands.add_parser(action, help='Verify a backup or restore it to a new directory')
        sub.add_argument('backup', type=Path)
        if action == 'restore':
            sub.add_argument('destination', type=Path)
            sub.add_argument('--confirm', action='store_true')
            sub.add_argument('--confirm-no-auth', action='store_true', help='Confirm the restored instance has no auth database')
        sub.add_argument('--backup-id', required=True)
        sub.add_argument('--manifest-sha256', required=True)
        sub.add_argument('--instance-id', default=os.getenv('CUTFLOW_INSTANCE_ID'))
    restored = commands.add_parser('verify-restored', help='Verify a restored directory before any writers start')
    restored.add_argument('destination', type=Path)
    restored.add_argument('--backup-id', required=True)
    restored.add_argument('--recovery-id', required=True)
    restored.add_argument('--restored-manifest-sha256', required=True)
    restored.add_argument('--instance-id', default=os.getenv('CUTFLOW_INSTANCE_ID'))
    restored.add_argument('--confirm-offline', action='store_true')
    restored_diagnose = commands.add_parser('diagnose-restored-job-ownership',
                                            help='Inspect a locked restored batch without unlocking it')
    restored_diagnose.add_argument('destination', type=Path)
    restored_diagnose.add_argument('--backup-id', required=True)
    restored_diagnose.add_argument('--recovery-id', required=True)
    restored_diagnose.add_argument('--restored-manifest-sha256', required=True)
    restored_diagnose.add_argument('--instance-id', default=os.getenv('CUTFLOW_INSTANCE_ID'))
    restored_diagnose.add_argument('--confirm-offline', action='store_true')
    restored_diagnose.add_argument('--limit', type=int, default=50)
    restored_diagnose.add_argument('--after')
    args = parser.parse_args()
    try:
        if args.action == 'create':
            result = create_backup(args.destination, args.projects, args.jobs, args.uploads, args.artifacts,
                                   args.auth, args.instance_id, args.recovery_id, args.confirm_offline, args.confirm_no_auth)
        elif args.action == 'diagnose-job-ownership':
            result = diagnose_job_ownership(args.projects, args.jobs, args.uploads, args.artifacts, args.auth,
                                            args.instance_id, args.recovery_id, args.confirm_offline,
                                            args.confirm_no_auth, args.limit, args.after)
        elif args.action == 'diagnose-upload-integrity':
            result = diagnose_upload_integrity(args.projects, args.jobs, args.uploads, args.artifacts, args.auth,
                                               args.instance_id, args.recovery_id, args.confirm_offline,
                                               args.confirm_no_auth, args.limit, args.after)
        elif args.action == 'diagnose-backup-job-ownership':
            result = diagnose_backup_job_ownership(args.backup, args.backup_id, args.manifest_sha256,
                                                   args.instance_id, args.confirm_offline, args.limit, args.after)
        elif args.action == 'verify':
            prefix_stats = {}
            manifest = inspect_backup(args.backup, args.backup_id, args.manifest_sha256, args.instance_id, prefix_stats)
            result = {'status': 'verified', 'backupId': manifest['backupId'], 'instanceId': manifest['instanceId'],
                      'fileCount': len(manifest['files']), 'hasAuth': manifest['hasAuth'],
                      'sourceRecoveryId': manifest['sourceRecoveryId'],
                      'unconfirmedExecutions': manifest['unconfirmedExecutions'], **prefix_stats}
        elif args.action == 'restore':
            result = restore_backup(args.backup, args.destination, args.backup_id, args.manifest_sha256,
                                    args.instance_id, args.confirm, args.confirm_no_auth)
        elif args.action == 'diagnose-restored-job-ownership':
            result = diagnose_restored_job_ownership(args.destination, args.backup_id, args.instance_id,
                                                     args.recovery_id, args.restored_manifest_sha256,
                                                     args.confirm_offline, args.limit, args.after)
        else:
            result = verify_restored(args.destination, args.backup_id, args.instance_id, args.recovery_id,
                                     args.restored_manifest_sha256, args.confirm_offline)
    except (BackupError, InstanceError, OSError, sqlite3.Error, RecursionError) as exc:
        error = str(exc) if isinstance(exc, (BackupError, InstanceError)) else 'BACKUP_OPERATION_FAILED'
        print(json.dumps({'error': error}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
