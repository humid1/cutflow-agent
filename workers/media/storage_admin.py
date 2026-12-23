"""Verify known local project residuals and compact local SQLite databases."""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from pathlib import Path

SIDECARS = ('-wal', '-shm', '-journal')
PROJECT_ID = re.compile(r'^[0-9a-f]{32}$')


def _open_readonly(database: Path) -> sqlite3.Connection:
    if not database.is_file():
        raise ValueError('DATABASE_NOT_FOUND')
    db = sqlite3.connect(database, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def _json_present(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return True
    return bool(parsed)


def _sidecars(databases: list[Path]) -> list[dict]:
    found = []
    seen = set()
    for database in databases:
        for suffix in SIDECARS:
            path = Path(str(database) + suffix)
            if path in seen or not path.exists():
                continue
            seen.add(path)
            found.append({'path': path.name, 'sizeBytes': path.stat().st_size})
    return found


def verify_project(projects_db: Path, project_id: str, jobs_db: Path | None = None,
                   uploads_db: Path | None = None, upload_id: str | None = None,
                   artifacts: Path | None = None) -> dict:
    if not isinstance(project_id, str) or not PROJECT_ID.fullmatch(project_id):
        raise ValueError('INVALID_PROJECT')
    if upload_id is not None and (not isinstance(upload_id, str) or not PROJECT_ID.fullmatch(upload_id)):
        raise ValueError('INVALID_UPLOAD')
    with _open_readonly(projects_db) as db:
        project = db.execute('SELECT lifecycle_state, scrubbed_at, topic, transcript, cues '
                             'FROM projects WHERE id=?', (project_id,)).fetchone()
        counts = {
            'revisions': db.execute('SELECT count(*) FROM revisions WHERE project_id=?', (project_id,)).fetchone()[0],
            'projectRequests': db.execute('SELECT count(*) FROM project_requests WHERE project_id=?', (project_id,)).fetchone()[0],
            'intentRequests': db.execute('SELECT count(*) FROM intent_requests WHERE project_id=?', (project_id,)).fetchone()[0],
            'revisionRequests': db.execute('SELECT count(*) FROM revision_requests WHERE project_id=?', (project_id,)).fetchone()[0],
        }
    project_report = {
        'exists': project is not None,
        'lifecycleState': project['lifecycle_state'] if project else None,
        'scrubbed': bool(project and project['scrubbed_at'] is not None),
        'hasTopic': bool(project and project['topic']),
        'hasTranscript': bool(project and _json_present(project['transcript'])),
        'hasCues': bool(project and _json_present(project['cues'])),
        **counts,
    }
    residuals = []
    if project is not None and (not project_report['scrubbed'] or project_report['hasTopic']
                                or project_report['hasTranscript'] or project_report['hasCues']
                                or any(counts.values())):
        residuals.append('project_data')

    jobs_report = {'checked': False, 'count': 0, 'executions': 0, 'retryLinks': 0, 'requestRows': 0,
                   'dedupeRows': 0, 'artifacts': []}
    job_ids = []
    if jobs_db is not None:
        with _open_readonly(jobs_db) as db:
            rows = db.execute(
                "SELECT id FROM jobs WHERE "
                "CASE WHEN json_valid(payload) THEN json_extract(payload, '$.projectId') END=? OR "
                "CASE WHEN json_valid(result) THEN json_extract(result, '$.projectId') END=?",
                (project_id, project_id)).fetchall()
            job_ids = [row['id'] for row in rows]
            jobs_report['checked'] = True
            jobs_report['count'] = len(job_ids)
            if job_ids:
                marks = ','.join('?' for _ in job_ids)
                jobs_report['executions'] = db.execute(
                    f'SELECT count(*) FROM job_executions WHERE job_id IN ({marks})', job_ids).fetchone()[0]
                jobs_report['retryLinks'] = db.execute(
                    f'SELECT count(*) FROM job_retries WHERE original_job_id IN ({marks}) OR retry_job_id IN ({marks})',
                    job_ids + job_ids).fetchone()[0]
                jobs_report['requestRows'] = db.execute(
                    f'SELECT count(*) FROM job_requests WHERE job_id IN ({marks})', job_ids).fetchone()[0]
                jobs_report['dedupeRows'] = db.execute(
                    f'SELECT count(*) FROM job_deduplication WHERE job_id IN ({marks})', job_ids).fetchone()[0]
    if artifacts is not None and artifacts.is_dir() and job_ids:
        for path in sorted(artifacts.iterdir(), key=lambda item: item.name):
            if any(path.name.startswith(prefix) for job_id in job_ids
                   for prefix in (job_id + '-', '.cutflow-render-' + job_id + '-', '.cf-a-' + job_id + '-')):
                jobs_report['artifacts'].append(path.name)
    if (jobs_report['count'] or jobs_report['executions'] or jobs_report['retryLinks']
            or jobs_report['requestRows'] or jobs_report['dedupeRows'] or jobs_report['artifacts']):
        residuals.append('project_jobs')
    if jobs_report['artifacts']:
        residuals.append('artifact_files')

    upload_report = {'checked': False, 'uploadId': upload_id, 'rowExists': False, 'fileExists': False,
                     'requestRows': 0}
    if uploads_db is not None and upload_id is not None:
        with _open_readonly(uploads_db) as db:
            upload_report['checked'] = True
            upload_report['rowExists'] = db.execute('SELECT 1 FROM uploads WHERE id=?', (upload_id,)).fetchone() is not None
            upload_report['requestRows'] = db.execute('SELECT count(*) FROM upload_requests WHERE upload_id=?',
                                                       (upload_id,)).fetchone()[0]
        upload_report['fileExists'] = (uploads_db.parent / (upload_id + '.bin')).is_file()
    if upload_report['rowExists'] or upload_report['fileExists'] or upload_report['requestRows']:
        residuals.append('upload_data')

    databases = [projects_db]
    if jobs_db is not None:
        databases.append(jobs_db)
    if uploads_db is not None:
        databases.append(uploads_db)
    sidecars = _sidecars(databases)
    if sidecars:
        residuals.append('sqlite_sidecar_files')
    return {
        'projectId': project_id,
        'project': project_report,
        'jobs': jobs_report,
        'upload': upload_report,
        'auxiliaryFiles': sidecars,
        'knownResiduals': residuals,
        'knownDataCleared': not residuals,
        'note': '仅检查已知本地记录、可识别文件和 SQLite 侧车文件，不代表备份或物理介质已清除。',
    }


def compact_database(database: Path) -> dict:
    if not database.is_file():
        raise ValueError('DATABASE_NOT_FOUND')
    before = database.stat().st_size
    db = sqlite3.connect(database, timeout=10, isolation_level=None)
    try:
        db.execute('PRAGMA secure_delete=ON')
        db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        db.execute('VACUUM')
        integrity = db.execute('PRAGMA integrity_check').fetchone()[0]
        if integrity != 'ok':
            raise ValueError('INTEGRITY_CHECK_FAILED')
    finally:
        db.close()
    return {'database': database.name, 'beforeBytes': before, 'afterBytes': database.stat().st_size,
            'integrity': 'ok', 'sidecars': _sidecars([database])}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    verify = commands.add_parser('verify-project', help='Report known local residuals for one project')
    verify.add_argument('projects_db', type=Path)
    verify.add_argument('project_id')
    verify.add_argument('--jobs-db', type=Path)
    verify.add_argument('--uploads-db', type=Path)
    verify.add_argument('--upload-id')
    verify.add_argument('--artifacts', type=Path)
    compact = commands.add_parser('compact', help='Checkpoint WAL and VACUUM local SQLite databases')
    compact.add_argument('databases', type=Path, nargs='+')
    compact.add_argument('--confirm', action='store_true')
    args = parser.parse_args()
    try:
        if args.command == 'verify-project':
            result = verify_project(args.projects_db, args.project_id, args.jobs_db,
                                    args.uploads_db, args.upload_id, args.artifacts)
        else:
            if not args.confirm:
                print(json.dumps({'error': 'CONFIRMATION_REQUIRED'}, ensure_ascii=False))
                return 1
            result = {'databases': [compact_database(path) for path in args.databases]}
    except (ValueError, sqlite3.Error, OSError) as exc:
        error = str(exc) if isinstance(exc, ValueError) and exc.args and str(exc).isupper() else 'OPERATION_FAILED'
        print(json.dumps({'error': error}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
