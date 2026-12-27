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
RECOVERY_MARKER = '.cutflow-recovery.json'
RESTORE_SENTINEL = '.cutflow-restore-incomplete'
_ID = re.compile(r'^[0-9a-f]{32}$')
_TABLE = 'cutflow_instance_identity'
_RECOVERY_TABLE = 'cutflow_recovery_identity'
_USE_ENV = object()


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


def _read_dir_marker(path: Path, role: str, marker_name: str, id_field: str) -> str | None:
    if not path.is_dir():
        raise InstanceError('INSTANCE_STORE_UNAVAILABLE')
    marker = path / marker_name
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
    if (not isinstance(data, dict) or set(data) != {id_field, 'role', 'version'}
            or not isinstance(data[id_field], str) or not _ID.fullmatch(data[id_field])
            or data['role'] != role or type(data['version']) is not int or data['version'] != 1):
        raise InstanceError('INSTANCE_MARKER_INVALID')
    return data[id_field]


def _read_dir(path: Path, role: str) -> str | None:
    return _read_dir_marker(path, role, MARKER, 'instanceId')


def _read(role: str, kind: str, path: Path) -> str | None:
    return _read_db(path, role) if kind == 'db' else _read_dir(path, role)


def _read_recovery(role: str, kind: str, path: Path) -> str | None:
    if kind == 'dir':
        return _read_dir_marker(path, role, RECOVERY_MARKER, 'recoveryId')
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_RECOVERY_TABLE,)).fetchone():
                return None
            rows = db.execute(f'SELECT recovery_id, role, version FROM {_RECOVERY_TABLE}').fetchall()
    except (sqlite3.Error, OSError):
        raise InstanceError('INSTANCE_RECOVERY_MARKER_INVALID') from None
    if len(rows) != 1:
        raise InstanceError('INSTANCE_RECOVERY_MARKER_INVALID')
    value, actual_role, version = rows[0]
    if not isinstance(value, str) or not _ID.fullmatch(value) or actual_role != role or type(version) is not int or version != 1:
        raise InstanceError('INSTANCE_RECOVERY_MARKER_INVALID')
    return value


def _check_incomplete(items: list[tuple[str, str, Path]]) -> None:
    for _, kind, path in items:
        start = path.resolve() if kind == 'dir' else path.resolve().parent
        for parent in (start, *start.parents):
            marker = parent / RESTORE_SENTINEL
            try:
                marker.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                raise InstanceError('INSTANCE_STORE_UNAVAILABLE') from None
            raise InstanceError('INSTANCE_RESTORE_INCOMPLETE')


def _verify_values(items: list[tuple[str, str, Path]], allow_incomplete: bool = False) -> tuple[str, str | None]:
    if not items:
        raise InstanceError('INSTANCE_CONFIGURATION_MISSING')
    _validate_paths(items)
    if not allow_incomplete:
        _check_incomplete(items)
    values = [_read(*item) for item in items]
    if any(value is None for value in values):
        raise InstanceError('INSTANCE_UNBOUND')
    if len(set(values)) != 1:
        raise InstanceError('INSTANCE_MISMATCH')
    recovered = [_read_recovery(*item) for item in items]
    if len(set(recovered)) != 1:
        raise InstanceError('INSTANCE_RECOVERY_MISMATCH')
    return values[0], recovered[0]


def verify(items: list[tuple[str, str, Path]]) -> str:
    return _verify_values(items)[0]


def require_expected(actual: str, expected: str | None) -> str:
    if not isinstance(expected, str) or not _ID.fullmatch(expected):
        raise InstanceError('INSTANCE_EXPECTED_ID_REQUIRED')
    if actual != expected:
        raise InstanceError('INSTANCE_CHANGED')
    return actual


def verify_expected(items: list[tuple[str, str, Path]], expected: str | None, recovery_id=_USE_ENV) -> str:
    """Reject even a consistent replacement of every configured component."""
    if not isinstance(expected, str) or not _ID.fullmatch(expected):
        raise InstanceError('INSTANCE_EXPECTED_ID_REQUIRED')
    actual, recovered = _verify_values(items)
    require_expected(actual, expected)
    recovery_id = os.getenv('CUTFLOW_RECOVERY_ID') if recovery_id is _USE_ENV else recovery_id
    if recovered is not None and (not isinstance(recovery_id, str) or not _ID.fullmatch(recovery_id)):
        raise InstanceError('INSTANCE_RECOVERY_ID_REQUIRED')
    if recovered != (recovery_id or None):
        raise InstanceError('INSTANCE_RECOVERY_CHANGED')
    return actual


def verify_databases(paths: list[Path], recovery_id=_USE_ENV) -> str:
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
    actual, recovered = _verify_values(items)
    recovery_id = os.getenv('CUTFLOW_RECOVERY_ID') if recovery_id is _USE_ENV else recovery_id
    if recovered is not None and (not isinstance(recovery_id, str) or not _ID.fullmatch(recovery_id)):
        raise InstanceError('INSTANCE_RECOVERY_ID_REQUIRED')
    if recovered != (recovery_id or None):
        raise InstanceError('INSTANCE_RECOVERY_CHANGED')
    return actual


def bind(items: list[tuple[str, str, Path]]) -> str:
    """Explicit operator binding. Existing valid markers are never replaced."""
    if not items:
        raise InstanceError('INSTANCE_CONFIGURATION_MISSING')
    _validate_paths(items)
    _check_incomplete(items)
    values = [_read(*item) for item in items]
    recovery_values = [_read_recovery(*item) for item in items]
    if any(value is not None for value in recovery_values) and (len(set(recovery_values)) != 1 or any(value is None for value in values)):
        raise InstanceError('INSTANCE_RECOVERY_MISMATCH')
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
