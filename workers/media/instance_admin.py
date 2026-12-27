"""Create, bind or check a local CutFlow instance's storage associations."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'apps' / 'api'))
from instance_identity import InstanceError, bind, components, verify, verify_expected, _verify_values, _validate_paths
from local_jobs import LocalJobs
from local_revisions import LocalRevisions
from local_uploads import LocalUploads
from auth_store import AuthStore


def _check_schema(items) -> None:
    expected = {'projects': ('projects', {'id', 'transcript', 'cues'}),
                'jobs': ('jobs', {'id', 'kind', 'payload', 'state'}),
                'uploads_db': ('uploads', {'id', 'size', 'digest', 'state'}),
                'auth': ('accounts', {'id', 'active'})}
    for role, kind, path in items:
        if kind != 'db':
            if not path.is_dir():
                raise InstanceError('INSTANCE_STORE_UNAVAILABLE')
            continue
        if not path.is_file():
            raise InstanceError('INSTANCE_STORE_UNAVAILABLE')
        table, columns = expected[role]
        try:
            from contextlib import closing
            with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
                actual = {row[1] for row in db.execute(f'PRAGMA table_info({table})')}
                if not columns <= actual:
                    raise InstanceError('INSTANCE_STORE_INVALID')
        except sqlite3.Error:
            raise InstanceError('INSTANCE_STORE_INVALID') from None


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='strict')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('create', 'bind', 'check'))
    parser.add_argument('--projects', type=Path, required=True)
    parser.add_argument('--jobs', type=Path, required=True)
    parser.add_argument('--uploads', type=Path, required=True)
    parser.add_argument('--artifacts', type=Path, required=True)
    parser.add_argument('--auth', type=Path)
    parser.add_argument('--confirm', action='store_true')
    parser.add_argument('--expected-id', help='Independently recorded instance ID for check')
    parser.add_argument('--expected-recovery-id', default=os.getenv('CUTFLOW_RECOVERY_ID'),
                        help='Independently recorded restored backup ID for check')
    args = parser.parse_args()
    items = components(args.projects, args.jobs, args.uploads, args.artifacts, args.auth)
    try:
        _validate_paths(items)
        if args.action != 'check' and not args.confirm:
            raise InstanceError('CONFIRMATION_REQUIRED')
        if args.expected_id is not None and args.action != 'check':
            raise InstanceError('EXPECTED_ID_ONLY_FOR_CHECK')
        if args.action == 'create':
            for _, kind, path in items:
                if kind == 'db' and path.exists():
                    raise InstanceError('INSTANCE_PATH_NOT_EMPTY')
                if kind == 'dir' and path.exists() and (not path.is_dir() or any(path.iterdir())):
                    raise InstanceError('INSTANCE_PATH_NOT_EMPTY')
            args.projects.parent.mkdir(parents=True, exist_ok=True)
            args.jobs.parent.mkdir(parents=True, exist_ok=True)
            args.artifacts.mkdir(parents=True, exist_ok=True)
            if args.auth:
                args.auth.parent.mkdir(parents=True, exist_ok=True)
            LocalRevisions(args.projects)
            LocalJobs(args.jobs)
            LocalUploads(args.uploads)
            if args.auth:
                AuthStore(args.auth)
        _check_schema(items)
        identity = verify(items) if args.action == 'check' else bind(items)
        recovery = None
        if args.action == 'check':
            verify_expected(items, args.expected_id or identity, args.expected_recovery_id, args.auth is not None)
            recovery = _verify_values(items)[1]
    except (InstanceError, OSError, sqlite3.Error) as exc:
        print(json.dumps({'error': str(exc) if isinstance(exc, InstanceError) else 'INSTANCE_OPERATION_FAILED'}))
        return 1
    print(json.dumps({'instanceId': identity, 'recoveryId': recovery, 'status': 'verified',
                      'components': [item[0] for item in items]}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
