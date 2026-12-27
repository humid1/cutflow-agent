"""Aggregate per-project compute seconds and known local storage bytes without media content."""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'apps' / 'api'))
from instance_identity import components as instance_components, verify_expected

MAX_LIMIT = 1000


def _open(database: Path) -> sqlite3.Connection:
    if not database.is_file():
        raise ValueError('DATABASE_NOT_FOUND')
    db = sqlite3.connect(database, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def _safe_file_bytes(root: Path | None, name: str, pattern: str) -> int:
    if root is None or not isinstance(name, str) or re.fullmatch(pattern, name) is None:
        return 0
    resolved_root = root.resolve()
    candidate = (resolved_root / name)
    try:
        if candidate.is_symlink() or not candidate.is_file():
            return 0
        resolved = candidate.resolve()
        if resolved.parent != resolved_root:
            return 0
        return resolved.stat().st_size
    except OSError:
        return 0


def build_report(projects_db: Path, jobs_db: Path | None = None, uploads_dir: Path | None = None,
                 artifacts_dir: Path | None = None, since_hours: float | None = None,
                 limit: int = 50, instance_id: str | None = None) -> dict:
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError('INVALID_LIMIT')
    if since_hours is not None and (not isinstance(since_hours, (int, float)) or isinstance(since_hours, bool) or since_hours <= 0):
        raise ValueError('INVALID_SINCE_HOURS')

    verify_expected(instance_components(projects_db, jobs_db, uploads_dir, artifacts_dir),
                    instance_id if instance_id is not None else os.getenv('CUTFLOW_INSTANCE_ID'))

    pdb = _open(projects_db)
    try:
        now = pdb.execute('SELECT unixepoch()').fetchone()[0]
        projects = pdb.execute('SELECT id, upload_id, created_at, lifecycle_state FROM projects ORDER BY created_at, rowid').fetchall()
        active_upload_owners: dict[str, int] = {}
        for row in pdb.execute("SELECT upload_id, count(*) AS n FROM projects WHERE lifecycle_state='ACTIVE' "
                               'AND upload_id IS NOT NULL GROUP BY upload_id').fetchall():
            active_upload_owners[row['upload_id']] = row['n']
    finally:
        pdb.close()

    cutoff = None if since_hours is None else now - since_hours * 3600
    selected = [row for row in projects if cutoff is None or row['created_at'] >= cutoff]
    selected_ids = {row['id'] for row in selected}
    upload_usage: dict[str, int] = {}
    for row in selected:
        if row['upload_id']:
            upload_usage[row['upload_id']] = upload_usage.get(row['upload_id'], 0) + 1

    jobs_by_project: dict[str, list[dict]] = {pid: [] for pid in selected_ids}
    uploads_by_job: dict[str, str] = {}
    attempt_seconds: dict[str, int] = {}
    attempt_counts: dict[str, int] = {}
    job_results: dict[str, dict] = {}

    jobs_available = jobs_db is not None
    if jobs_available:
        try:
            jdb = _open(jobs_db)
        except (ValueError, sqlite3.Error):
            jobs_available = False
        else:
            try:
                jnow = jdb.execute('SELECT unixepoch()').fetchone()[0]
                for row in jdb.execute('SELECT id, kind, payload, result FROM jobs').fetchall():
                    job_results[row['id']] = {'kind': row['kind'], 'result': row['result']}
                    for field in ('payload', 'result'):
                        raw = row[field]
                        if not raw:
                            continue
                        try:
                            parsed = json.loads(raw)
                        except (TypeError, ValueError):
                            continue
                        if isinstance(parsed, dict) and isinstance(parsed.get('projectId'), str):
                            pid = parsed['projectId']
                            if pid in jobs_by_project and all(j['id'] != row['id'] for j in jobs_by_project[pid]):
                                jobs_by_project[pid].append({'id': row['id'], 'kind': row['kind']})
                    try:
                        payload = json.loads(row['payload']) if row['payload'] else {}
                    except (TypeError, ValueError):
                        payload = {}
                    if isinstance(payload, dict) and isinstance(payload.get('uploadId'), str):
                        uploads_by_job[row['id']] = payload['uploadId']
                for row in jdb.execute('SELECT job_id, started_at, finished_at FROM job_attempts').fetchall():
                    end = row['finished_at'] if row['finished_at'] is not None else jnow
                    seconds = max(0, end - row['started_at'])
                    attempt_seconds[row['job_id']] = attempt_seconds.get(row['job_id'], 0) + seconds
                    attempt_counts[row['job_id']] = attempt_counts.get(row['job_id'], 0) + 1
            except sqlite3.Error:
                jobs_available = False
            finally:
                jdb.close()

    entries = []
    for row in selected:
        jobs = jobs_by_project.get(row['id'], [])
        by_kind: dict[str, dict] = {}
        compute_seconds = 0
        attempts_total = 0
        artifact_bytes = 0
        for job in jobs:
            kind = job['kind']
            entry = by_kind.setdefault(kind, {'jobs': 0, 'attempts': 0, 'computeSeconds': 0})
            entry['jobs'] += 1
            sec = attempt_seconds.get(job['id'], 0)
            att = attempt_counts.get(job['id'], 0)
            entry['computeSeconds'] += sec
            entry['attempts'] += att
            compute_seconds += sec
            attempts_total += att
            result_raw = job_results.get(job['id'], {}).get('result')
            if result_raw:
                try:
                    result_obj = json.loads(result_raw)
                except (TypeError, ValueError):
                    result_obj = None
                if isinstance(result_obj, dict) and isinstance(result_obj.get('artifact'), str):
                    artifact_bytes += _safe_file_bytes(
                        artifacts_dir, result_obj['artifact'],
                        re.escape(job['id']) + r'-[0-9a-f]{32}\.mp4')
        upload_id = row['upload_id']
        source_bytes = 0
        shared_source = False
        if upload_id:
            shared_source = upload_usage.get(upload_id, 0) > 1 or active_upload_owners.get(upload_id, 0) > 1
            source_bytes = _safe_file_bytes(uploads_dir, upload_id + '.bin', r'[0-9a-f]{32}\.bin')
        entries.append({
            'id': row['id'],
            'lifecycleState': row['lifecycle_state'],
            'jobs': by_kind,
            'jobCount': len(jobs),
            'attempts': attempts_total,
            'computeSeconds': compute_seconds,
            'sourceBytes': source_bytes,
            'sourceShared': shared_source,
            'artifactBytes': artifact_bytes,
        })

    totals = {
        'projects': len(entries),
        'jobCount': sum(e['jobCount'] for e in entries),
        'computeSeconds': sum(e['computeSeconds'] for e in entries),
        'artifactBytes': sum(e['artifactBytes'] for e in entries),
        'unsharedSourceBytes': sum(e['sourceBytes'] for e in entries if not e['sourceShared']),
        'sharedSourceBytes': sum(e['sourceBytes'] for e in entries if e['sourceShared']),
    }
    entries.sort(key=lambda e: (-e['computeSeconds'] - e['artifactBytes'] // (1024 * 1024), e['id']))
    return {
        'generatedAt': now,
        'sinceHours': since_hours,
        'jobsDiagnosticsAvailable': jobs_available,
        'totals': totals,
        'projects': entries[:limit],
        'hasMore': len(entries) > limit,
        'note': '仅汇总本地任务实际执行秒数（不含排队等待）与已知文件字节数；共享原片单独列出不可直接相加计费，不代表云账单或外部模型费用。',
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('projects_db', type=Path)
    parser.add_argument('--jobs-db', type=Path)
    parser.add_argument('--uploads-dir', type=Path)
    parser.add_argument('--artifacts-dir', type=Path)
    parser.add_argument('--since-hours', type=float, default=None)
    parser.add_argument('--limit', type=int, default=50)
    parser.add_argument('--instance-id', default=os.getenv('CUTFLOW_INSTANCE_ID'))
    args = parser.parse_args()
    try:
        report = build_report(args.projects_db, args.jobs_db, args.uploads_dir,
                              args.artifacts_dir, args.since_hours, args.limit, args.instance_id)
    except (ValueError, sqlite3.Error, OSError) as exc:
        error = str(exc) if isinstance(exc, ValueError) and exc.args and str(exc).isupper() else 'OPERATION_FAILED'
        print(json.dumps({'error': error}, ensure_ascii=False))
        return 1
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
