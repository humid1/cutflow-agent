"""Verify known local project residuals and compact local SQLite databases."""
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
from instance_identity import InstanceError, MARKER, RECOVERY_MARKER, components as instance_components, verify_expected, verify_databases, require_expected

if __package__:
    from .artifact_cleanup import FINAL, TEMP, ANALYSIS
else:
    from artifact_cleanup import FINAL, TEMP, ANALYSIS

SIDECARS = ('-wal', '-shm', '-journal')
PROJECT_ID = re.compile(r'^[0-9a-f]{32}$')


def _open_readonly(database: Path) -> sqlite3.Connection:
    if not database.is_file():
        raise ValueError('DATABASE_NOT_FOUND')
    db = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def _json_present(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return True
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return True
    # These columns are expected to contain arrays; malformed or different
    # JSON types cannot be treated as proof that the original data was scrubbed.
    return not isinstance(parsed, list) or bool(parsed)


def _sidecars(databases: list[Path]) -> list[dict]:
    found = []
    seen = set()
    for database in databases:
        for suffix in SIDECARS:
            path = Path(str(database) + suffix)
            if path in seen:
                continue
            try:
                metadata = path.lstat()
            except FileNotFoundError:
                continue
            seen.add(path)
            found.append({'path': path.name, 'sizeBytes': metadata.st_size})
    return found


def verify_project(projects_db: Path, project_id: str, jobs_db: Path | None = None,
                   uploads_db: Path | None = None, upload_id: str | None = None,
                   artifacts: Path | None = None, instance_id: str | None = None) -> dict:
    if not isinstance(project_id, str) or not PROJECT_ID.fullmatch(project_id):
        raise ValueError('INVALID_PROJECT')
    if upload_id is not None and (not isinstance(upload_id, str) or not PROJECT_ID.fullmatch(upload_id)):
        raise ValueError('INVALID_UPLOAD')
    if not projects_db.is_file():
        raise ValueError('DATABASE_NOT_FOUND')
    identity_error = None
    try:
        if uploads_db is not None and uploads_db.resolve() != (uploads_db.parent / 'uploads.sqlite').resolve():
            raise InstanceError('INSTANCE_STORE_UNAVAILABLE')
        verify_expected(instance_components(projects_db, jobs_db,
                        uploads_db.parent if uploads_db is not None else None, artifacts),
                        instance_id if instance_id is not None else os.getenv('CUTFLOW_INSTANCE_ID'))
    except (InstanceError, OSError) as exc:
        identity_error = str(exc) if isinstance(exc, InstanceError) else 'INSTANCE_STORE_UNAVAILABLE'
    if identity_error:
        unverified = ['instance_identity_unverified']
        if jobs_db is None:
            unverified.append('jobs_db_not_provided')
        if artifacts is None:
            unverified.append('artifacts_directory_not_provided')
        elif not artifacts.is_dir():
            unverified.append('artifacts_directory_unavailable')
        if uploads_db is None:
            unverified.append('uploads_db_not_provided')
        return {'projectId': project_id, 'instanceIdentity': 'unverified', 'project': None,
                'association': {'status': 'unknown', 'hasUpload': None, 'expiresAt': None},
                'jobs': {'checked': False}, 'upload': {'checked': False, 'notApplicable': False},
                'auxiliaryFiles': [], 'knownResiduals': [], 'verificationComplete': False,
                'unverifiedChecks': unverified, 'checkedDataClear': None, 'knownDataCleared': None,
                'note': '实例归属无法确认，未扫描业务数据；null 表示无法确认，不代表已清除。'}
    supplied_upload_id = upload_id
    association = {'status': 'unknown', 'hasUpload': None, 'expiresAt': None}
    association_problem = None
    with closing(_open_readonly(projects_db)) as db:
        project = db.execute('SELECT lifecycle_state, scrubbed_at, topic, keyword, intent_id, duration_ms, transcript, cues, upload_id, owner_id '
                             'FROM projects WHERE id=?', (project_id,)).fetchone()
        association_exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_cleanup_associations'").fetchone()
        record = (db.execute('SELECT has_upload, upload_id, recorded_at, expires_at, unixepoch() AS now '
                             'FROM project_cleanup_associations WHERE project_id=?', (project_id,)).fetchone()
                  if association_exists else None)
        if project is not None and project['scrubbed_at'] is None:
            current_upload = project['upload_id']
            if current_upload is not None and (not isinstance(current_upload, str) or not PROJECT_ID.fullmatch(current_upload)):
                association_problem = 'invalid_project_upload_reference'
            else:
                association = {'status': 'project_record', 'hasUpload': current_upload is not None, 'expiresAt': None}
                if supplied_upload_id is not None and supplied_upload_id != current_upload:
                    association_problem = 'upload_id_does_not_match_project'
                upload_id = current_upload
        elif project is not None and record is not None:
            valid = (project['lifecycle_state'] == 'DELETING' and project['upload_id'] is None
                     and type(project['scrubbed_at']) is int
                     and type(record['has_upload']) is int and record['has_upload'] in (0, 1)
                     and type(record['recorded_at']) is int and type(record['expires_at']) is int
                     and record['recorded_at'] <= project['scrubbed_at']
                     and record['expires_at'] > record['recorded_at']
                     and ((record['has_upload'] == 0 and record['upload_id'] is None)
                          or (record['has_upload'] == 1 and isinstance(record['upload_id'], str)
                              and PROJECT_ID.fullmatch(record['upload_id']) is not None)))
            if not valid:
                association_problem = 'cleanup_association_invalid'
                association['status'] = 'invalid'
            elif record['expires_at'] <= record['now']:
                association_problem = 'cleanup_association_expired'
                association['status'] = 'expired'
            else:
                association = {'status': 'retained', 'hasUpload': bool(record['has_upload']),
                               'expiresAt': record['expires_at']}
                if supplied_upload_id is not None and supplied_upload_id != record['upload_id']:
                    association_problem = 'upload_id_does_not_match_project'
                upload_id = record['upload_id']
        counts = {
            'revisions': db.execute('SELECT count(*) FROM revisions WHERE project_id=?', (project_id,)).fetchone()[0],
            'projectRequests': db.execute('SELECT count(*) FROM project_requests WHERE project_id=?', (project_id,)).fetchone()[0],
            'intentRequests': db.execute('SELECT count(*) FROM intent_requests WHERE project_id=?', (project_id,)).fetchone()[0],
            'revisionRequests': db.execute('SELECT count(*) FROM revision_requests WHERE project_id=?', (project_id,)).fetchone()[0],
        }
        observation_unavailable = False
        observation_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_cleanup_observations'").fetchone()
        try:
            counts['cleanupObservations'] = (db.execute('SELECT count(*) FROM project_cleanup_observations WHERE project_id=?',
                                                        (project_id,)).fetchone()[0] if observation_table else 0)
        except sqlite3.Error:
            counts['cleanupObservations'] = 0
            observation_unavailable = True
        active_upload_references = (db.execute(
            "SELECT count(*) FROM projects WHERE upload_id=? AND lifecycle_state='ACTIVE'", (upload_id,)).fetchone()[0]
            if upload_id is not None else None)
    project_report = {
        'exists': project is not None,
        'lifecycleState': project['lifecycle_state'] if project else None,
        'scrubbed': bool(project and project['scrubbed_at'] is not None),
        'hasTopic': bool(project and project['topic']),
        'hasKeyword': bool(project and project['keyword']),
        'hasIntentId': bool(project and project['intent_id']),
        'hasUploadReference': bool(project and project['upload_id']),
        'hasDuration': bool(project and project['duration_ms']),
        'hasTranscript': bool(project and _json_present(project['transcript'])),
        'hasCues': bool(project and _json_present(project['cues'])),
        **counts,
    }
    residuals = []
    unverified = []
    if identity_error:
        unverified.append('instance_identity_unverified')
    if observation_unavailable:
        unverified.append('cleanup_observations_unavailable')
    if project is None:
        unverified.append('project_not_found')
    elif association_problem is not None:
        unverified.append(association_problem)
    elif association['status'] == 'unknown':
        unverified.append('original_upload_association_unknown')
    if active_upload_references:
        unverified.append('upload_has_active_project_references')
    if project is not None and (project_report['lifecycleState'] != 'DELETING' or not project_report['scrubbed'] or project_report['hasTopic']
                                or project_report['hasKeyword'] or project_report['hasIntentId']
                                or project_report['hasUploadReference'] or project_report['hasDuration']
                                or project_report['hasTranscript'] or project_report['hasCues']
                                or any(counts.values())):
        residuals.append('project_data')

    jobs_report = {'checked': False, 'count': 0, 'uploadJobCount': 0, 'executions': 0, 'retryLinks': 0, 'requestRows': 0,
                   'dedupeRows': 0, 'artifacts': [], 'unattributedArtifactCount': 0, 'unrecognizedEntryCount': 0,
                   'unattributableJobCount': 0, 'orphanRelationCount': 0}
    job_ids = []
    all_job_ids = set()
    if jobs_db is not None:
        with closing(_open_readonly(jobs_db)) as db:
            rows = db.execute(
                "SELECT id FROM jobs WHERE "
                "CASE WHEN json_valid(payload) THEN json_extract(payload, '$.projectId') END=? OR "
                "CASE WHEN json_valid(result) THEN json_extract(result, '$.projectId') END=? OR "
                "(? IS NOT NULL AND CASE WHEN json_valid(payload) THEN json_extract(payload, '$.uploadId') END=?)",
                (project_id, project_id, upload_id, upload_id)).fetchall()
            job_ids = [row['id'] for row in rows]
            jobs_report['checked'] = True
            jobs_report['count'] = len(job_ids)
            if upload_id is not None:
                jobs_report['uploadJobCount'] = db.execute(
                    "SELECT count(*) FROM jobs WHERE CASE WHEN json_valid(payload) THEN json_extract(payload, '$.uploadId') END=?",
                    (upload_id,)).fetchone()[0]
            for row in db.execute('SELECT id,kind,payload,result FROM jobs'):
                all_job_ids.add(row['id'])
                try:
                    if not isinstance(row['id'], str) or not PROJECT_ID.fullmatch(row['id']):
                        raise ValueError('Invalid job identifier')
                    payload = json.loads(row['payload'])
                    result = json.loads(row['result']) if row['result'] is not None else None
                    if not isinstance(payload, dict) or (row['result'] is not None and not isinstance(result, dict)):
                        raise ValueError('Invalid job data')
                    if row['kind'] in ('preview', 'export'):
                        subjects = [value for value in (payload.get('projectId'), (result or {}).get('projectId')) if value is not None]
                    elif row['kind'] == 'analyze':
                        if payload.get('projectId') is not None:
                            raise ValueError('Ambiguous analysis ownership')
                        subjects = [payload.get('uploadId')]
                    else:
                        subjects = []
                    if (not subjects or any(not isinstance(value, str) or not PROJECT_ID.fullmatch(value) for value in subjects)
                            or len(set(subjects)) != 1):
                        raise ValueError('Ambiguous job ownership')
                except (TypeError, ValueError):
                    jobs_report['unattributableJobCount'] += 1
            if jobs_report['unattributableJobCount']:
                unverified.append('unattributable_job_metadata')
            for table in ('job_requests', 'job_deduplication', 'job_executions', 'job_attempts', 'job_stage_events'):
                jobs_report['orphanRelationCount'] += db.execute(
                    f'SELECT count(*) FROM {table} t LEFT JOIN jobs j ON j.id=t.job_id WHERE j.id IS NULL').fetchone()[0]
            for table in ('job_retries', 'job_retry_requests'):
                jobs_report['orphanRelationCount'] += db.execute(
                    f'SELECT count(*) FROM {table} t LEFT JOIN jobs a ON a.id=t.original_job_id '
                    'LEFT JOIN jobs b ON b.id=t.retry_job_id WHERE a.id IS NULL OR b.id IS NULL').fetchone()[0]
            if jobs_report['orphanRelationCount']:
                unverified.append('orphan_job_relations')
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
    else:
        unverified.append('jobs_db_not_provided')
    if artifacts is None:
        unverified.append('artifacts_directory_not_provided')
    elif not artifacts.is_dir():
        unverified.append('artifacts_directory_unavailable')
    elif jobs_db is None:
        unverified.append('artifact_attribution_requires_jobs_db')
    else:
        for path in sorted(artifacts.iterdir(), key=lambda item: item.name):
            if path.name in (MARKER, RECOVERY_MARKER) and identity_error is None:
                continue
            if any(path.name.startswith(prefix) for job_id in job_ids
                   for prefix in (job_id + '-', '.cutflow-render-' + job_id + '-', '.cf-a-' + job_id + '-')):
                jobs_report['artifacts'].append(path.name)
            match = FINAL.fullmatch(path.name) or TEMP.fullmatch(path.name) or ANALYSIS.fullmatch(path.name)
            if match and match[1] not in all_job_ids:
                jobs_report['unattributedArtifactCount'] += 1
            elif not match:
                jobs_report['unrecognizedEntryCount'] += 1
        if jobs_report['unattributedArtifactCount']:
            unverified.append('unattributed_artifacts')
        if jobs_report['unrecognizedEntryCount']:
            unverified.append('unrecognized_artifact_entries')
    if (jobs_report['count'] or jobs_report['executions'] or jobs_report['retryLinks']
            or jobs_report['requestRows'] or jobs_report['dedupeRows'] or jobs_report['artifacts']):
        residuals.append('project_jobs')
    if jobs_report['artifacts']:
        residuals.append('artifact_files')

    no_upload = association['hasUpload'] is False and association_problem is None
    upload_report = {'checked': no_upload, 'notApplicable': no_upload, 'uploadId': upload_id,
                     'rowExists': False, 'fileExists': False, 'requestRows': 0, 'integrityRows': 0, 'integritySegments': 0,
                     'activeProjectReferences': active_upload_references}
    if uploads_db is None and not no_upload:
        unverified.append('uploads_db_not_provided')
    if upload_id is None and not no_upload and 'upload_id_not_provided' not in unverified:
        unverified.append('upload_id_not_provided')
    if uploads_db is not None and upload_id is not None:
        with closing(_open_readonly(uploads_db)) as db:
            upload_report['checked'] = True
            columns = {row['name'] for row in db.execute('PRAGMA table_info(uploads)')}
            if 'owner_id' in columns:
                upload_row = db.execute('SELECT owner_id FROM uploads WHERE id=?', (upload_id,)).fetchone()
                if upload_row is not None and project is not None and upload_row['owner_id'] != project['owner_id']:
                    unverified.append('upload_owner_mismatch')
            else:
                upload_row = db.execute('SELECT 1 FROM uploads WHERE id=?', (upload_id,)).fetchone()
                if upload_row is not None:
                    unverified.append('upload_owner_unverifiable')
            upload_report['rowExists'] = upload_row is not None
            upload_report['requestRows'] = db.execute('SELECT count(*) FROM upload_requests WHERE upload_id=?',
                                                       (upload_id,)).fetchone()[0]
            tables = {row['name'] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND "
                                                         "name IN ('upload_integrity','upload_integrity_segments')")}
            if len(tables) == 1:
                unverified.append('upload_integrity_schema_incomplete')
            if 'upload_integrity' in tables:
                upload_report['integrityRows'] = db.execute('SELECT count(*) FROM upload_integrity WHERE upload_id=?',
                                                            (upload_id,)).fetchone()[0]
            if 'upload_integrity_segments' in tables:
                upload_report['integritySegments'] = db.execute('SELECT count(*) FROM upload_integrity_segments WHERE upload_id=?',
                                                                (upload_id,)).fetchone()[0]
        upload_path = uploads_db.parent / (upload_id + '.bin')
        try:
            upload_path.lstat()
            upload_report['fileExists'] = True
        except FileNotFoundError:
            pass
    if (upload_report['rowExists'] or upload_report['fileExists'] or upload_report['requestRows']
            or upload_report['integrityRows'] or upload_report['integritySegments']):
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
        'instanceIdentity': 'verified' if identity_error is None else 'unverified',
        'project': project_report,
        'association': association,
        'jobs': jobs_report,
        'upload': upload_report,
        'auxiliaryFiles': sidecars,
        'knownResiduals': residuals,
        'verificationComplete': not unverified,
        'unverifiedChecks': unverified,
        'checkedDataClear': not residuals,
        'knownDataCleared': False if residuals else (True if not unverified else None),
        'note': '仅检查已提供范围内的本地记录、可识别文件和 SQLite 侧车文件；跨库及目录检查不是原子快照，null 表示证据不足，不代表备份或物理介质已清除。',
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
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='strict')
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    verify = commands.add_parser('verify-project', help='Report known local residuals for one project')
    verify.add_argument('projects_db', type=Path)
    verify.add_argument('project_id')
    verify.add_argument('--jobs-db', type=Path)
    verify.add_argument('--uploads-db', type=Path)
    verify.add_argument('--upload-id')
    verify.add_argument('--artifacts', type=Path)
    verify.add_argument('--require-clear', action='store_true',
                        help='Exit nonzero unless all supported checks are complete and clear')
    verify.add_argument('--instance-id', default=os.getenv('CUTFLOW_INSTANCE_ID'))
    compact = commands.add_parser('compact', help='Checkpoint WAL and VACUUM local SQLite databases')
    compact.add_argument('databases', type=Path, nargs='+')
    compact.add_argument('--confirm', action='store_true')
    compact.add_argument('--instance-id', default=os.getenv('CUTFLOW_INSTANCE_ID'))
    args = parser.parse_args()
    try:
        if args.command == 'verify-project':
            result = verify_project(args.projects_db, args.project_id, args.jobs_db,
                                    args.uploads_db, args.upload_id, args.artifacts, args.instance_id)
        else:
            if not args.confirm:
                print(json.dumps({'error': 'CONFIRMATION_REQUIRED'}, ensure_ascii=False))
                return 1
            require_expected(verify_databases(args.databases), args.instance_id)
            result = {'databases': [compact_database(path) for path in args.databases]}
    except (ValueError, sqlite3.Error, OSError) as exc:
        error = str(exc) if isinstance(exc, ValueError) and exc.args and str(exc).isupper() else 'OPERATION_FAILED'
        print(json.dumps({'error': error}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    if args.command == 'verify-project' and args.require_clear and result['knownDataCleared'] is not True:
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
