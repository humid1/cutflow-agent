"""Summarize local deletion receipts and known cleanup blockers without exposing media content."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'apps' / 'api'))
from local_revisions import CLEANUP_OBSERVATIONS
from instance_identity import InstanceError, components as instance_components, verify_expected


def _open(database: Path) -> sqlite3.Connection:
    if not database.is_file():
        raise ValueError('DATABASE_NOT_FOUND')
    db = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def _project_job_ids(db: sqlite3.Connection, project_id: str) -> list[str]:
    rows = db.execute(
        "SELECT id FROM jobs WHERE "
        "CASE WHEN json_valid(payload) THEN json_extract(payload, '$.projectId') END=? OR "
        "CASE WHEN json_valid(result) THEN json_extract(result, '$.projectId') END=?",
        (project_id, project_id)).fetchall()
    return [row['id'] for row in rows]


def _upload_job_ids(db: sqlite3.Connection, upload_id: str | None) -> list[str]:
    if not upload_id:
        return []
    rows = db.execute(
        "SELECT id FROM jobs WHERE "
        "CASE WHEN json_valid(payload) THEN json_extract(payload, '$.uploadId') END=?",
        (upload_id,)).fetchall()
    return [row['id'] for row in rows]


def _has_unconfirmed(db: sqlite3.Connection, job_ids: list[str]) -> bool:
    if not job_ids:
        return False
    marks = ','.join('?' for _ in job_ids)
    return db.execute(f'SELECT 1 FROM job_executions WHERE job_id IN ({marks}) AND stopped_at IS NULL LIMIT 1',
                      job_ids).fetchone() is not None


def build_report(projects_db: Path, jobs_db: Path | None = None, limit: int = 100,
                 instance_id: str | None = None) -> dict:
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError('INVALID_LIMIT')
    try:
        verify_expected(instance_components(projects=projects_db, jobs=jobs_db),
                        instance_id if instance_id is not None else os.getenv('CUTFLOW_INSTANCE_ID'))
        identity_verified = True
    except (InstanceError, OSError):
        identity_verified = False
    db = _open(projects_db)
    try:
        now = db.execute('SELECT unixepoch()').fetchone()[0]
        rows = db.execute("SELECT id, deleting_at, scrubbed_at, upload_id FROM projects "
                          "WHERE lifecycle_state='DELETING' ORDER BY deleting_at, rowid").fetchall()
        retired = {row['upload_id']: row for row in db.execute(
            'SELECT upload_id, cleaned_at FROM retiring_uploads').fetchall()}
        active_uploads = {row['upload_id'] for row in db.execute(
            "SELECT DISTINCT upload_id FROM projects WHERE lifecycle_state='ACTIVE' AND upload_id IS NOT NULL").fetchall()}
        has_observations = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_cleanup_observations'").fetchone()
        try:
            observations = ({row['project_id']: row for row in db.execute(
                'SELECT project_id, reason, observed_at FROM project_cleanup_observations').fetchall()}
                if has_observations else {})
        except sqlite3.Error:
            observations = {}
    finally:
        db.close()
    jobs = None
    diagnostics_unavailable = not identity_verified
    if jobs_db is not None and identity_verified:
        try:
            jobs = _open(jobs_db)
            malformed = jobs.execute("SELECT 1 FROM jobs WHERE "
                "CASE WHEN json_valid(payload) THEN json_type(payload) ELSE NULL END IS NOT 'object' OR "
                "(result IS NOT NULL AND CASE WHEN json_valid(result) THEN json_type(result) ELSE NULL END IS NOT 'object') LIMIT 1").fetchone()
            orphan = jobs.execute('SELECT 1 FROM job_executions e LEFT JOIN jobs j ON j.id=e.job_id '
                                  'WHERE e.stopped_at IS NULL AND j.id IS NULL LIMIT 1').fetchone()
            diagnostics_unavailable = diagnostics_unavailable or malformed is not None or orphan is not None
        except (ValueError, sqlite3.Error):
            diagnostics_unavailable = True
    items = []
    try:
        for row in rows:
            state = 'RESIDUAL_REVIEW' if row['scrubbed_at'] is not None else 'CLEANING'
            age = max(0, now - row['deleting_at']) if row['deleting_at'] is not None else 0
            blocker = None
            if state == 'CLEANING':
                if jobs_db is None or diagnostics_unavailable or jobs is None:
                    blocker = 'DIAGNOSTICS_UNAVAILABLE'
                else:
                    upload_id = row['upload_id']
                    retire_row = retired.get(upload_id) if upload_id else None
                    if retire_row is not None and upload_id in active_uploads:
                        blocker = 'CONSISTENCY_REVIEW'
                    else:
                        retired_pending = upload_id if retire_row is not None and retire_row['cleaned_at'] is None else None
                        try:
                            job_ids = _project_job_ids(jobs, row['id']) + _upload_job_ids(jobs, retired_pending)
                            if _has_unconfirmed(jobs, job_ids):
                                blocker = 'UNCONFIRMED_EXECUTION'
                        except sqlite3.Error:
                            blocker = 'DIAGNOSTICS_UNAVAILABLE'
            observation = observations.get(row['id'])
            last_attempt = ({'lastAttempt': {'reason': observation['reason'], 'observedAt': observation['observed_at']}}
                            if state == 'CLEANING' and observation and observation['reason'] in CLEANUP_OBSERVATIONS
                            and type(observation['observed_at']) is int and observation['observed_at'] > 0 else {})
            items.append({'id': row['id'], 'state': state, 'startedAt': row['deleting_at'],
                          'ageSeconds': age, **({'blocker': blocker} if blocker else {}), **last_attempt})
    finally:
        if jobs is not None:
            jobs.close()
    by_state: dict[str, int] = {}
    by_blocker: dict[str, int] = {}
    by_last_attempt: dict[str, int] = {}
    for item in items:
        by_state[item['state']] = by_state.get(item['state'], 0) + 1
        if item.get('blocker'):
            by_blocker[item['blocker']] = by_blocker.get(item['blocker'], 0) + 1
        if item.get('lastAttempt'):
            reason = item['lastAttempt']['reason']
            by_last_attempt[reason] = by_last_attempt.get(reason, 0) + 1
    return {
        'generatedAt': now,
        'instanceIdentity': 'verified' if identity_verified else 'unverified',
        'totalDeleting': len(items),
        'byState': by_state,
        'byBlocker': by_blocker,
        'byLastAttempt': by_last_attempt,
        'oldestAgeSeconds': max((item['ageSeconds'] for item in items), default=0),
        'deletions': items[:limit],
        'hasMore': len(items) > limit,
        'note': '仅汇总本地数据库中的清理状态与已知阻塞，不证明文件、备份或物理介质已清除。',
    }


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='strict')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('projects_db', type=Path)
    parser.add_argument('--jobs-db', type=Path)
    parser.add_argument('--limit', type=int, default=100)
    parser.add_argument('--instance-id', default=os.getenv('CUTFLOW_INSTANCE_ID'))
    args = parser.parse_args()
    try:
        report = build_report(args.projects_db, args.jobs_db, args.limit, args.instance_id)
    except (ValueError, sqlite3.Error, OSError) as exc:
        error = str(exc) if isinstance(exc, ValueError) and exc.args and str(exc).isupper() else 'OPERATION_FAILED'
        print(json.dumps({'error': error}, ensure_ascii=False))
        return 1
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
