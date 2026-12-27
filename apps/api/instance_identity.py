"""Local instance association markers. These are not authentication or tamper protection."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import uuid
from contextlib import closing
from pathlib import Path

MARKER = '.cutflow-instance.json'
_ID = re.compile(r'^[0-9a-f]{32}$')
_TABLE = 'cutflow_instance_identity'


class InstanceError(ValueError):
    pass


def components(projects: Path | None = None, jobs: Path | None = None,
               uploads: Path | None = None, artifacts: Path | None = None,
               auth: Path | None = None) -> list[tuple[str, str, Path]]:
    result = []
    for role, path in (('projects', projects), ('jobs', jobs), ('auth', auth)):
        if path is not None:
            result.append((role, 'db', Path(path)))
    if uploads is not None:
        result.extend([('uploads', 'dir', Path(uploads)), ('uploads_db', 'db', Path(uploads) / 'uploads.sqlite')])
    if artifacts is not None:
        result.append(('artifacts', 'dir', Path(artifacts)))
    return result


def _validate_paths(items: list[tuple[str, str, Path]]) -> None:
    dbs = [p.resolve() for _, kind, p in items if kind == 'db']
    if len(set(dbs)) != len(dbs):
        raise InstanceError('INSTANCE_PATH_CONFLICT')
    directories = [p.resolve() for _, kind, p in items if kind == 'dir']
    if len(directories) == 2 and (directories[0] == directories[1] or directories[0] in directories[1].parents
                                  or directories[1] in directories[0].parents):
        raise InstanceError('INSTANCE_PATH_CONFLICT')


def _read_db(path: Path, role: str) -> str | None:
    if not path.is_file():
        raise InstanceError('INSTANCE_STORE_UNAVAILABLE')
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_TABLE,)).fetchone()
            if not exists:
                return None
            rows = db.execute(f'SELECT instance_id, role, version FROM {_TABLE}').fetchall()
    except (sqlite3.Error, OSError):
        raise InstanceError('INSTANCE_MARKER_INVALID') from None
    if len(rows) != 1:
        raise InstanceError('INSTANCE_MARKER_INVALID')
    value, actual_role, version = rows[0]
    if not isinstance(value, str) or not _ID.fullmatch(value) or actual_role != role or type(version) is not int or version != 1:
        raise InstanceError('INSTANCE_MARKER_INVALID')
    return value


def _read_dir(path: Path, role: str) -> str | None:
    if not path.is_dir():
        raise InstanceError('INSTANCE_STORE_UNAVAILABLE')
    marker = path / MARKER
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise InstanceError('INSTANCE_MARKER_INVALID') from None
    if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 or getattr(os.path, 'isjunction', lambda _: False)(marker):
        raise InstanceError('INSTANCE_MARKER_INVALID')
    try:
        def unique(pairs):
            data = {}
            for key, value in pairs:
                if key in data:
                    raise ValueError('duplicate field')
                data[key] = value
            return data
        data = json.loads(marker.read_text(encoding='utf-8'), object_pairs_hook=unique)
    except (OSError, UnicodeError, ValueError):
        raise InstanceError('INSTANCE_MARKER_INVALID') from None
    if (not isinstance(data, dict) or set(data) != {'instanceId', 'role', 'version'}
            or not isinstance(data['instanceId'], str) or not _ID.fullmatch(data['instanceId'])
            or data['role'] != role or type(data['version']) is not int or data['version'] != 1):
        raise InstanceError('INSTANCE_MARKER_INVALID')
    return data['instanceId']


def _read(role: str, kind: str, path: Path) -> str | None:
    return _read_db(path, role) if kind == 'db' else _read_dir(path, role)


def verify(items: list[tuple[str, str, Path]]) -> str:
    if not items:
        raise InstanceError('INSTANCE_CONFIGURATION_MISSING')
    _validate_paths(items)
    values = [_read(*item) for item in items]
    if any(value is None for value in values):
        raise InstanceError('INSTANCE_UNBOUND')
    if len(set(values)) != 1:
        raise InstanceError('INSTANCE_MISMATCH')
    return values[0]


def require_expected(actual: str, expected: str | None) -> str:
    if not isinstance(expected, str) or not _ID.fullmatch(expected):
        raise InstanceError('INSTANCE_EXPECTED_ID_REQUIRED')
    if actual != expected:
        raise InstanceError('INSTANCE_CHANGED')
    return actual


def verify_expected(items: list[tuple[str, str, Path]], expected: str | None) -> str:
    """Reject even a consistent replacement of every configured component."""
    if not isinstance(expected, str) or not _ID.fullmatch(expected):
        raise InstanceError('INSTANCE_EXPECTED_ID_REQUIRED')
    return require_expected(verify(items), expected)


def verify_databases(paths: list[Path]) -> str:
    """Validate identity across a heterogeneous list before modifying any database."""
    if not paths or len({path.resolve() for path in paths}) != len(paths):
        raise InstanceError('INSTANCE_PATH_CONFLICT')
    items = []
    for path in paths:
        if not path.is_file():
            raise InstanceError('INSTANCE_STORE_UNAVAILABLE')
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
                row = db.execute(f'SELECT role FROM {_TABLE}').fetchall()
        except sqlite3.Error:
            raise InstanceError('INSTANCE_UNBOUND') from None
        if len(row) != 1 or row[0][0] not in {'projects', 'jobs', 'uploads_db', 'auth'}:
            raise InstanceError('INSTANCE_MARKER_INVALID')
        items.append((row[0][0], 'db', path))
    return verify(items)


def bind(items: list[tuple[str, str, Path]]) -> str:
    """Explicit operator binding. Existing valid markers are never replaced."""
    if not items:
        raise InstanceError('INSTANCE_CONFIGURATION_MISSING')
    _validate_paths(items)
    values = [_read(*item) for item in items]
    present = {value for value in values if value is not None}
    if len(present) > 1:
        raise InstanceError('INSTANCE_MISMATCH')
    instance_id = next(iter(present)) if present else uuid.uuid4().hex
    for (role, kind, path), current in zip(items, values):
        if current is not None:
            continue
        if kind == 'db':
            try:
                with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, timeout=10)) as db:
                    db.execute('BEGIN IMMEDIATE')
                    db.execute(f'CREATE TABLE IF NOT EXISTS {_TABLE} '
                               '(singleton INTEGER PRIMARY KEY CHECK(singleton=1), instance_id TEXT NOT NULL, '
                               'role TEXT NOT NULL, version INTEGER NOT NULL)')
                    rows = db.execute(f'SELECT instance_id, role, version FROM {_TABLE}').fetchall()
                    if rows and rows != [(instance_id, role, 1)]:
                        raise InstanceError('INSTANCE_MISMATCH')
                    if not rows:
                        db.execute(f'INSERT INTO {_TABLE} VALUES (1, ?, ?, 1)', (instance_id, role))
                    db.commit()
            except sqlite3.Error:
                raise InstanceError('INSTANCE_BIND_FAILED') from None
        else:
            marker = path / MARKER
            payload = json.dumps({'instanceId': instance_id, 'role': role, 'version': 1}, separators=(',', ':')).encode('utf-8')
            try:
                with marker.open('xb') as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
            except FileExistsError:
                if _read_dir(path, role) != instance_id:
                    raise InstanceError('INSTANCE_MISMATCH') from None
            except OSError:
                raise InstanceError('INSTANCE_BIND_FAILED') from None
    return verify(items)
