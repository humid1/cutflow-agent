"""Summarize local job states, stages, durations and desensitized failure fields."""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
import sys
from pathlib import Path


def _percentile(values: list[int], ratio: float) -> int:
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(ratio * len(ordered)) - 1))
    return ordered[index]


def build_report(database: Path, since_hours: float | None = None) -> dict:
    if not database.is_file():
        raise ValueError('DATABASE_NOT_FOUND')
    if since_hours is not None and (not isinstance(since_hours, (int, float)) or since_hours <= 0):
        raise ValueError('INVALID_SINCE_HOURS')
    db = sqlite3.connect(database, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        now = db.execute('SELECT unixepoch()').fetchone()[0]
        rows = db.execute('SELECT id, kind, state, stage, result, created, finished_at, unixepoch() AS now '
                          'FROM jobs ORDER BY created, id').fetchall()
        executions = db.execute('SELECT job_id FROM job_executions WHERE stopped_at IS NULL').fetchall()
        stage_rows = db.execute('SELECT job_id, attempt, stage, entered_at FROM job_stage_events '
                                'ORDER BY job_id, attempt, id').fetchall()
        attempt_rows = db.execute('SELECT job_id, attempt, finished_at FROM job_attempts').fetchall()
    finally:
        db.close()
    cutoff = None if since_hours is None else now - since_hours * 3600
    jobs = [row for row in rows if cutoff is None or row['created'] >= cutoff]
    job_ids = {row['id'] for row in jobs}
    by_kind: dict[str, dict] = {}
    by_state: dict[str, int] = {}
    by_stage: dict[str, int] = {}
    failures_by_stage: dict[str, int] = {}
    failures_by_code: dict[str, int] = {}
    durations: dict[str, list[int]] = {}
    failed = 0
    for row in jobs:
        kind, state, stage = row['kind'], row['state'], row['stage']
        entry = by_kind.setdefault(kind, {'total': 0, 'SUCCEEDED': 0, 'FAILED': 0, 'CANCELLED': 0,
                                          'QUEUED': 0, 'RUNNING': 0})
        entry['total'] += 1
        if state in entry:
            entry[state] += 1
        by_state[state] = by_state.get(state, 0) + 1
        by_stage[stage] = by_stage.get(stage, 0) + 1
        end = row['finished_at']
        if end is None and state in ('QUEUED', 'RUNNING'):
            end = row['now']
        if end is None:
            end = row['created']
        durations.setdefault(kind, []).append(max(0, end - row['created']))
        if state == 'FAILED':
            failed += 1
            result = {}
            if row['result']:
                try:
                    parsed = json.loads(row['result'])
                    if isinstance(parsed, dict):
                        result = parsed
                except (TypeError, ValueError):
                    result = {}
            failure_stage = result.get('stage') if isinstance(result.get('stage'), str) else stage
            failure_code = result.get('code') if isinstance(result.get('code'), str) else 'none'
            failures_by_stage[failure_stage] = failures_by_stage.get(failure_stage, 0) + 1
            failures_by_code[failure_code] = failures_by_code.get(failure_code, 0) + 1
    duration_summary = {}
    for kind, values in durations.items():
        duration_summary[kind] = {
            'count': len(values),
            'medianSeconds': round(statistics.median(values), 2),
            'p95Seconds': _percentile(values, 0.95),
            'maxSeconds': max(values),
        }
    finished_map = {(row['job_id'], row['attempt']): row['finished_at'] for row in attempt_rows
                    if row['job_id'] in job_ids}
    grouped: dict[tuple[str, int], list] = {}
    for row in stage_rows:
        if row['job_id'] in job_ids and row['attempt'] > 0:
            grouped.setdefault((row['job_id'], row['attempt']), []).append(row)
    stage_durations: dict[str, list[int]] = {}
    for key, events in grouped.items():
        for index, event in enumerate(events):
            end = events[index + 1]['entered_at'] if index + 1 < len(events) else finished_map.get(key)
            if end is None:
                end = now
            stage_durations.setdefault(event['stage'], []).append(max(0, end - event['entered_at']))
    stage_summary = {}
    for stage, values in stage_durations.items():
        stage_summary[stage] = {
            'count': len(values),
            'medianSeconds': round(statistics.median(values), 2),
            'p95Seconds': _percentile(values, 0.95),
            'maxSeconds': max(values),
        }
    return {
        'generatedAt': now,
        'sinceHours': since_hours,
        'total': len(jobs),
        'byKind': by_kind,
        'byState': by_state,
        'byStage': by_stage,
        'failures': {'total': failed, 'byStage': failures_by_stage, 'byCode': failures_by_code},
        'durationsSeconds': duration_summary,
        'stageDurationsSeconds': stage_summary,
        'unconfirmedExecutions': sum(1 for row in executions if row['job_id'] in job_ids),
        'note': '只汇总任务状态、阶段、耗时和脱敏错误字段，不输出素材、原话、字幕或内部路径。',
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--since-hours', type=float, default=None)
    args = parser.parse_args()
    try:
        report = build_report(args.database, args.since_hours)
    except (ValueError, sqlite3.Error, OSError) as exc:
        error = str(exc) if isinstance(exc, ValueError) and exc.args and str(exc).isupper() else 'OPERATION_FAILED'
        print(json.dumps({'error': error}, ensure_ascii=False))
        return 1
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
