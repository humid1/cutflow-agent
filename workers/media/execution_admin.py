"""Inspect or explicitly resolve unconfirmed job executions on this trusted host."""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'apps' / 'api'))
from local_jobs import LocalJobs
from instance_identity import components as instance_components, verify_expected


def project_executions(database: Path, projects_database: Path, project_id: str, instance_id: str | None) -> dict:
    """Read only: identify candidate executions without claiming process termination."""
    if not re.fullmatch(r'[0-9a-f]{32}', project_id):
        raise ValueError('INVALID_PROJECT')
    if not projects_database.is_file():
        raise ValueError('PROJECT_DATABASE_NOT_FOUND')
    verify_expected(instance_components(projects=projects_database, jobs=database), instance_id)
    with closing(sqlite3.connect(projects_database.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as projects:
        projects.row_factory = sqlite3.Row
        project = projects.execute('SELECT lifecycle_state, scrubbed_at, upload_id, owner_id FROM projects WHERE id=?',
                                   (project_id,)).fetchone()
        if project is None or project['lifecycle_state'] != 'DELETING' or project['scrubbed_at'] is not None:
            raise ValueError('PROJECT_NOT_PENDING')
        upload = project['upload_id']
        retired = None
        if upload is not None:
            if not isinstance(upload, str) or not re.fullmatch(r'[0-9a-f]{32}', upload):
                raise ValueError('CONSISTENCY_REVIEW')
            retired = projects.execute('SELECT cleaned_at FROM retiring_uploads WHERE upload_id=?', (upload,)).fetchone()
            active = projects.execute("SELECT 1 FROM projects WHERE upload_id=? AND lifecycle_state='ACTIVE' LIMIT 1",
                                      (upload,)).fetchone()
            if retired is not None and active is not None:
                raise ValueError('CONSISTENCY_REVIEW')
            if retired is None and active is None:
                raise ValueError('CONSISTENCY_REVIEW')
            if retired is not None and retired['cleaned_at'] is None:
                owners = projects.execute('SELECT DISTINCT owner_id FROM projects WHERE upload_id=?', (upload,)).fetchall()
                if len(owners) != 1 or owners[0]['owner_id'] != project['owner_id']:
                    raise ValueError('CONSISTENCY_REVIEW')
            else:
                upload = None
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        if db.execute('SELECT 1 FROM job_executions e LEFT JOIN jobs j ON j.id=e.job_id '
                      'WHERE e.stopped_at IS NULL AND j.id IS NULL LIMIT 1').fetchone():
            raise ValueError('JOB_EXECUTIONS_UNVERIFIABLE')
        matching = []
        for row in db.execute('SELECT id, kind, payload, result, owner_id, state, token FROM jobs ORDER BY id'):
            try:
                payload = json.loads(row['payload'])
                result = json.loads(row['result']) if row['result'] is not None else None
            except (TypeError, ValueError):
                raise ValueError('JOB_METADATA_UNVERIFIABLE') from None
            if not isinstance(payload, dict) or (result is not None and not isinstance(result, dict)):
                raise ValueError('JOB_METADATA_UNVERIFIABLE')
            subjects = [value for value in (payload.get('projectId'), (result or {}).get('projectId')) if value is not None]
            project_match = project_id in subjects
            upload_match = upload is not None and payload.get('uploadId') == upload
            if not project_match and not upload_match:
                continue
            if (not isinstance(row['id'], str) or not re.fullmatch(r'[0-9a-f]{32}', row['id'])
                    or row['owner_id'] != project['owner_id']
                    or (project_match and any(value != project_id for value in subjects))
                    or (upload_match and (row['kind'] != 'analyze' or subjects))):
                raise ValueError('CONSISTENCY_REVIEW')
            matching.append((row['id'], row['state'], row['token']))
        executions = []
        for job_id, state, token in matching:
            if state == 'RUNNING' and (not token or db.execute(
                    'SELECT 1 FROM job_executions WHERE job_id=? AND token=? AND stopped_at IS NULL',
                    (job_id, token)).fetchone() is None):
                raise ValueError('JOB_EXECUTIONS_UNVERIFIABLE')
            rows = db.execute("SELECT e.job_id, e.token, j.kind, j.state, j.attempt, j.stage, "
                              "CASE WHEN j.state='RUNNING' AND j.token=e.token AND j.lease_until>unixepoch() "
                              "THEN 1 ELSE 0 END AS active_lease FROM job_executions e JOIN jobs j ON j.id=e.job_id "
                              "WHERE e.job_id=? AND e.stopped_at IS NULL ORDER BY e.token", (job_id,)).fetchall()
            executions.extend({'jobId': row['job_id'], 'token': row['token'], 'kind': row['kind'],
                               'state': row['state'], 'attempt': row['attempt'], 'stage': row['stage'],
                               'activeLease': bool(row['active_lease'])} for row in rows)
    return {'projectId': project_id, 'scope': 'project_and_retired_upload' if upload else 'project_only',
            'executions': executions,
            'note': '仅为非原子本机快照；不能证明进程或后代已退出，也不能验证数据库属于同一实例。'}


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='strict')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--instance-id', default=os.getenv('CUTFLOW_INSTANCE_ID'))
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('list', help='List unconfirmed executions (contains internal tokens)')
    scoped = commands.add_parser('list-project', help='List candidate unconfirmed executions for a pending project')
    scoped.add_argument('projects_database', type=Path)
    scoped.add_argument('project_id')
    confirm = commands.add_parser('confirm-stopped', help='Record operator confirmation that an execution exited')
    confirm.add_argument('job_id')
    confirm.add_argument('token', nargs='?')
    confirm.add_argument('--token-stdin', action='store_true', help='Read one token from standard input without echoing it')
    confirm.add_argument('--projects-db', type=Path, required=True)
    args = parser.parse_args()
    if args.command == 'confirm-stopped':
        if args.token_stdin == (args.token is not None):
            print(json.dumps({'error': 'TOKEN_SOURCE_INVALID'}))
            return 1
        if args.token_stdin:
            if sys.stdin.isatty():
                print(json.dumps({'error': 'TOKEN_STDIN_REQUIRED'}))
                return 1
            raw = sys.stdin.buffer.read(131)
            token_bytes = raw[:-2] if raw.endswith(b'\r\n') else raw[:-1] if raw.endswith(b'\n') else raw
            if not token_bytes or len(token_bytes) > 128 or any(byte < 32 or byte > 126 for byte in token_bytes):
                print(json.dumps({'error': 'TOKEN_INPUT_INVALID'}))
                return 1
            args.token = token_bytes.decode('ascii')
    if not args.database.is_file():
        print(json.dumps({'error': 'DATABASE_NOT_FOUND'}, ensure_ascii=False))
        return 1
    try:
        with closing(sqlite3.connect(args.database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {'jobs', 'job_executions'}.issubset(tables):
                raise ValueError('INVALID_JOBS_DATABASE')
    except (sqlite3.Error, OSError, ValueError):
        print(json.dumps({'error': 'INVALID_JOBS_DATABASE'}, ensure_ascii=False))
        return 1
    if args.command == 'list-project':
        try:
            print(json.dumps(project_executions(args.database, args.projects_database, args.project_id, args.instance_id), ensure_ascii=False))
            return 0
        except (ValueError, sqlite3.Error, OSError) as exc:
            error = str(exc) if isinstance(exc, ValueError) and str(exc).isupper() else 'OPERATION_FAILED'
            print(json.dumps({'error': error}, ensure_ascii=False))
            return 1
    if args.command == 'confirm-stopped':
        try:
            verify_expected(instance_components(projects=args.projects_db, jobs=args.database), args.instance_id)
        except (ValueError, OSError) as exc:
            error = str(exc) if isinstance(exc, ValueError) and str(exc).isupper() else 'OPERATION_FAILED'
            print(json.dumps({'error': error}, ensure_ascii=False))
            return 1
    else:
        try:
            verify_expected(instance_components(jobs=args.database), args.instance_id)
        except (ValueError, OSError) as exc:
            error = str(exc) if isinstance(exc, ValueError) and str(exc).isupper() else 'OPERATION_FAILED'
            print(json.dumps({'error': error}, ensure_ascii=False))
            return 1
    jobs = LocalJobs(args.database)
    if args.command == 'list':
        print(json.dumps({'executions': jobs.unconfirmed_executions()}, ensure_ascii=False))
        return 0
    try:
        changed = jobs.confirm_execution_stopped(args.job_id, args.token)
    except ValueError as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        return 1
    result = {'jobId': args.job_id, 'confirmed': changed}
    if not args.token_stdin:
        result['token'] = args.token
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
