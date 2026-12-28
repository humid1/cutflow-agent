"""Inspect or explicitly resolve unconfirmed job executions on this trusted host."""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from contextlib import ExitStack, closing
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
        LocalJobs._require_cleanup_metadata_valid(db)
        matching = []
        for row in db.execute('SELECT id, kind, payload, result, owner_id, state, token FROM jobs ORDER BY id'):
            try:
                payload = json.loads(row['payload'])
                result = json.loads(row['result']) if row['result'] is not None else None
            except (TypeError, ValueError, RecursionError):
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


def diagnose_project_consistency(database: Path, projects_database: Path, uploads_database: Path,
                                 project_id: str, instance_id: str | None, limit: int = 100) -> dict:
    """Report identifiable cleanup conflicts without exposing contents or changing state."""
    if not isinstance(project_id, str) or not re.fullmatch(r'[0-9a-f]{32}', project_id):
        raise ValueError('INVALID_PROJECT')
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError('INVALID_LIMIT')
    if uploads_database.resolve() != (uploads_database.parent / 'uploads.sqlite').resolve():
        raise ValueError('INVALID_UPLOAD_DATABASE')
    items = instance_components(projects=projects_database, jobs=database, uploads=uploads_database.parent)
    verify_expected(items, instance_id)
    with ExitStack() as stack:
        def open_db(path):
            if not path.is_file():
                raise ValueError('DATABASE_NOT_FOUND')
            db = stack.enter_context(closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)))
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            return db
        projects, jobs, uploads = open_db(projects_database), open_db(database), open_db(uploads_database)
        project = projects.execute('SELECT lifecycle_state, scrubbed_at, upload_id, owner_id FROM projects WHERE id=?',
                                   (project_id,)).fetchone()
        if project is None or project['lifecycle_state'] != 'DELETING' or project['scrubbed_at'] is not None:
            raise ValueError('PROJECT_NOT_PENDING')
        owner, upload_id = project['owner_id'], project['upload_id']
        project_issues, active_references, retired_pending = [], None, False
        if upload_id is not None:
            if not isinstance(upload_id, str) or not re.fullmatch(r'[0-9a-f]{32}', upload_id):
                project_issues.append('UPLOAD_REFERENCE_INVALID')
            else:
                retired = projects.execute('SELECT cleaned_at FROM retiring_uploads WHERE upload_id=?', (upload_id,)).fetchone()
                active_references = projects.execute("SELECT count(*) FROM projects WHERE upload_id=? AND lifecycle_state='ACTIVE'",
                                                     (upload_id,)).fetchone()[0]
                if retired and active_references:
                    project_issues.append('UPLOAD_ACTIVE_RETIREMENT_CONFLICT')
                elif not retired and not active_references:
                    project_issues.append('UPLOAD_RETIREMENT_MISSING')
                retired_pending = bool(retired and retired['cleaned_at'] is None and not active_references)
                if retired_pending:
                    owners = projects.execute('SELECT DISTINCT owner_id FROM projects WHERE upload_id=?', (upload_id,)).fetchall()
                    if len(owners) != 1 or owners[0]['owner_id'] != owner:
                        project_issues.append('UPLOAD_REFERENCE_OWNER_MISMATCH')
                    upload = uploads.execute('SELECT owner_id, state FROM uploads WHERE id=?', (upload_id,)).fetchone()
                    if upload is not None and upload['owner_id'] != owner:
                        project_issues.append('UPLOAD_OWNER_MISMATCH')
                    if upload is not None and upload['state'] != 'COMPLETE':
                        project_issues.append('UPLOAD_STATE_UNEXPECTED')
        orphan = jobs.execute('SELECT count(*) FROM job_executions e LEFT JOIN jobs j ON j.id=e.job_id '
                              'WHERE e.stopped_at IS NULL AND j.id IS NULL').fetchone()[0]
        entries, issue_count, malformed_unattributed = [], 0, 0
        for row in jobs.execute("SELECT id, kind, payload, result, owner_id, "
                                "CASE WHEN json_valid(payload) THEN json_type(payload) END AS payload_type, "
                                "CASE WHEN json_valid(result) THEN json_type(result) END AS result_type "
                                "FROM jobs ORDER BY id"):
            def parse(value, optional=False):
                if optional and value is None:
                    return None, True
                try:
                    decoded = json.loads(value)
                except (TypeError, ValueError, RecursionError):
                    return None, False
                return (decoded, True) if isinstance(decoded, dict) else (None, False)
            payload, payload_ok = parse(row['payload'])
            result, result_ok = parse(row['result'], True)
            payload_ok = payload_ok and row['payload_type'] == 'object'
            result_ok = result_ok and (row['result'] is None or row['result_type'] == 'object')
            subjects = [doc.get('projectId') for doc in (payload, result) if doc and doc.get('projectId') is not None]
            project_match = project_id in subjects
            upload_match = bool(retired_pending and payload and payload.get('uploadId') == upload_id)
            if not project_match and not upload_match:
                if not payload_ok or not result_ok:
                    malformed_unattributed += 1
                continue
            issues = []
            if not payload_ok or not result_ok:
                issues.append('JOB_DOCUMENT_INVALID')
            if row['owner_id'] != owner:
                issues.append('JOB_OWNER_MISMATCH')
            if project_match and (not subjects or any(subject != project_id for subject in subjects)):
                issues.append('JOB_PROJECT_REFERENCE_CONFLICT')
            if upload_match and (row['kind'] != 'analyze' or (payload and payload.get('projectId') is not None)):
                issues.append('UPLOAD_JOB_SCOPE_INVALID')
            job_id = row['id']
            valid_id = isinstance(job_id, str) and bool(re.fullmatch(r'[0-9a-f]{32}', job_id))
            if not valid_id:
                issues.append('JOB_ID_INVALID')
            artifact = result.get('artifact') if result else None
            if project_match and artifact is not None and (not valid_id or not isinstance(artifact, str) or
                    not re.fullmatch(re.escape(job_id) + r'-[0-9a-f]{32}\.mp4', artifact)):
                issues.append('JOB_ARTIFACT_INVALID')
            unconfirmed = jobs.execute('SELECT count(*) FROM job_executions WHERE job_id=? AND stopped_at IS NULL',
                                       (job_id,)).fetchone()[0]
            if issues or unconfirmed:
                issue_count += 1
                if len(entries) < limit:
                    scope = ('project_and_retired_upload' if project_match and upload_match else
                             'project' if project_match else 'retired_upload')
                    entries.append({'jobId': job_id if valid_id else None, 'scope': scope, 'issues': issues,
                                    'unconfirmedExecutions': unconfirmed})
        verify_expected(items, instance_id)
    return {'status': 'review', 'projectId': project_id, 'projectIssues': project_issues,
            'activeUploadReferences': active_references, 'retiredUploadPending': retired_pending,
            'jobs': entries, 'affectedJobCount': issue_count, 'truncated': issue_count > len(entries),
            'unattributedMalformedJobs': malformed_unattributed, 'unconfirmedOrphanExecutions': orphan,
            'note': '只读跨库观察；空结果不证明任务安全、进程已退出或清理完成。'}


def diagnose_global_unattributed(database: Path, projects_database: Path, instance_id: str | None,
                                 kind: str, confirm_offline: bool, limit: int = 100,
                                 after: str | None = None) -> dict:
    """Locate malformed task documents or unconfirmed orphan execution groups."""
    if not confirm_offline:
        raise ValueError('OFFLINE_CONFIRMATION_REQUIRED')
    if kind not in ('malformed', 'orphan'):
        raise ValueError('INVALID_DIAGNOSTIC_KIND')
    if type(limit) is not int or not 1 <= limit <= 1000 or (after is not None and
            (not isinstance(after, str) or not re.fullmatch(r'[0-9a-f]{32}', after))):
        raise ValueError('INVALID_DIAGNOSTIC_PAGE')
    items = instance_components(projects=projects_database, jobs=database)
    verify_expected(items, instance_id)
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        if kind == 'malformed':
            rows = db.execute("SELECT id, payload, result, "
                              "CASE WHEN json_valid(payload) THEN json_type(payload) END AS payload_type, "
                              "CASE WHEN json_valid(result) THEN json_type(result) END AS result_type "
                              "FROM jobs ORDER BY id")
        else:
            rows = db.execute('SELECT e.job_id AS id, count(*) AS amount FROM job_executions e '
                              'LEFT JOIN jobs j ON j.id=e.job_id WHERE j.id IS NULL AND e.stopped_at IS NULL '
                              'GROUP BY e.job_id ORDER BY e.job_id')
        entries, total, invalid_ids, next_after = [], 0, 0, None
        for row in rows:
            issues = []
            if kind == 'malformed':
                for field in ('payload', 'result'):
                    if field == 'result' and row[field] is None:
                        continue
                    try:
                        decoded = json.loads(row[field])
                        if not isinstance(decoded, dict) or row[field + '_type'] != 'object':
                            raise ValueError('invalid document')
                    except (TypeError, ValueError, RecursionError):
                        issues.append('PAYLOAD_INVALID' if field == 'payload' else 'RESULT_INVALID')
                if not issues:
                    continue
            else:
                issues = ['UNCONFIRMED_ORPHAN']
            total += 1
            identifier = row['id']
            if not isinstance(identifier, str) or not re.fullmatch(r'[0-9a-f]{32}', identifier):
                invalid_ids += 1
                continue
            if after is not None and identifier <= after:
                continue
            if len(entries) >= limit:
                if next_after is None:
                    next_after = entries[-1]['jobId']
                continue
            entry = {'jobId': identifier, 'issues': issues}
            if kind == 'orphan':
                entry['unconfirmedExecutions'] = row['amount']
            entries.append(entry)
        verify_expected(items, instance_id)
    return {'status': 'review', 'kind': kind, 'items': entries, 'totalAffected': total,
            'invalidIdentifierRecords': invalid_ids, 'nextAfter': next_after,
            'note': '只读观察，不证明项目归属、进程退出或清理完成；非法编号仅计数。'}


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
    diagnostic = commands.add_parser('diagnose-project', help='Inspect identifiable cleanup consistency issues without changing data')
    diagnostic.add_argument('projects_database', type=Path)
    diagnostic.add_argument('project_id')
    diagnostic.add_argument('--uploads-db', type=Path, required=True)
    diagnostic.add_argument('--limit', type=int, default=100)
    global_diagnostic = commands.add_parser('diagnose-global', help='Locate malformed jobs or unconfirmed orphan groups')
    global_diagnostic.add_argument('projects_database', type=Path)
    global_diagnostic.add_argument('--kind', choices=('malformed', 'orphan'), required=True)
    global_diagnostic.add_argument('--confirm-offline', action='store_true')
    global_diagnostic.add_argument('--limit', type=int, default=100)
    global_diagnostic.add_argument('--after')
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
    if args.command == 'diagnose-project':
        try:
            result = diagnose_project_consistency(args.database, args.projects_database, args.uploads_db,
                                                  args.project_id, args.instance_id, args.limit)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        except (ValueError, sqlite3.Error, OSError) as exc:
            error = str(exc) if isinstance(exc, ValueError) and str(exc).isupper() else 'OPERATION_FAILED'
            print(json.dumps({'error': error}, ensure_ascii=False))
            return 1
    if args.command == 'diagnose-global':
        try:
            result = diagnose_global_unattributed(args.database, args.projects_database, args.instance_id,
                                                  args.kind, args.confirm_offline, args.limit, args.after)
            print(json.dumps(result, ensure_ascii=False))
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
    if args.command == 'list':
        try:
            with closing(sqlite3.connect(args.database.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
                db.row_factory = sqlite3.Row
                db.execute('BEGIN')
                executions = LocalJobs._unconfirmed_executions_snapshot(db)
                verify_expected(instance_components(jobs=args.database), args.instance_id)
            print(json.dumps({'executions': executions}, ensure_ascii=False))
            return 0
        except (ValueError, sqlite3.Error, OSError) as exc:
            error = str(exc) if isinstance(exc, ValueError) and str(exc).isupper() else 'OPERATION_FAILED'
            print(json.dumps({'error': error}, ensure_ascii=False))
            return 1
    jobs = LocalJobs(args.database)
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
