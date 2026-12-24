"""Human time-savings and selection-to-first-playable stage metrics (docs/07-delivery.md §3).

Implements two definitions from docs/07-delivery.md §3:
1. 人工节省: 每人先记录惯用工具主动耗时 B 与剪序主动耗时 C，计算 (B-C)/B。配对任务需难度相近、
   均完成，未完成单列失败，补足 5 对有效记录。首轮目标：5 人配对节省比例的中位数 ≥ 30%。
2. 选片至首次可播放成片的总耗时分解（8 个阶段）: 文件摘要(fileSummary)、上传(upload)、排队(queue)、
   转写(transcribe)、挑片(pick)、人工审片(humanReview)、预览(preview)、导出(export)。
   保留失败项及原因，性能测试不足 20 个成功值时补测并同时报告总尝试数。

Anti-fabrication rules:
- Human active time (B, C) and human review time are NEVER estimated from machine job rows.
  Timeline JSON entries missing human stages report them as null and never enter the
  complete 8-stage distribution.
- Incomplete, abandoned, or non-comparable pairs (different task difficulty flagged by the
  recorder) are listed explicitly under `excludedOrFailedPairs` and never counted toward
  the 5 valid pairs. A negative saving ratio (CutFlow slower than habitual tool) is a
  valid record and is NOT discarded — cherry-picking negative values would bias the median.
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
from pathlib import Path

STAGE_KEYS = ('fileSummary', 'upload', 'queue', 'transcribe', 'pick', 'humanReview', 'preview', 'export')
STAGE_LABELS_ZH = {
    'fileSummary': '文件摘要', 'upload': '上传', 'queue': '排队', 'transcribe': '转写',
    'pick': '挑片', 'humanReview': '人工审片', 'preview': '预览', 'export': '导出',
}
TARGET_VALID_PAIRS = 5
TARGET_SAVINGS_MEDIAN = 0.30
TARGET_TIMED_SAMPLE_SIZE = 20

# Stages of an analysis job in job_stage_events -> mapped bucket.
_MACHINE_BUCKET = {
    'starting': 'queue', 'queued': 'queue', 'waiting_retry': 'queue',
    'probe': 'transcribe', 'extract_audio': 'transcribe', 'transcribe': 'transcribe', 'select': 'transcribe',
}


def median_nearest_p95(values: list[float]) -> dict:
    if not values:
        return {'count': 0, 'median': None, 'p95': None}
    ordered = sorted(values)
    rank = max(1, math.ceil(0.95 * len(ordered)))
    return {'count': len(ordered), 'median': round(float(statistics.median(ordered)), 4),
            'p95': round(float(ordered[rank - 1]), 4)}


def evaluate_human_savings(pairs: list[dict], official: bool = False) -> dict:
    """Evaluate paired time-savings records.

    Each entry in ``pairs``:
      {
        "pairId": "person1-taskA", "personId": "person1",
        "baselineSeconds": 420.0,      # B: 惯用工具主动耗时（秒）
        "cutflowSeconds": 210.0,       # C: 剪序主动耗时（秒）
        "completed": true,             # both B and C tasks completed to an accepted result
        "difficultyComparable": true,  # recorder confirms tasks have comparable difficulty
        "note": "optional",
        "synthetic": false             # true if this record is synthetic test data
      }
    For ``completed=false`` records baseline/cutflow seconds are optional (record what was
    spent, but never use partial seconds in the savings ratio).
    """
    if not isinstance(pairs, list) or not pairs:
        raise ValueError('pairs must be a non-empty list')
    valid = []
    excluded = []
    seen_ids = set()
    for idx, row in enumerate(pairs):
        if not isinstance(row, dict):
            raise ValueError(f'pairs[{idx}] must be an object')
        pair_id = row.get('pairId')
        person_id = row.get('personId')
        if not isinstance(pair_id, str) or not pair_id.strip():
            raise ValueError(f'pairs[{idx}] needs non-empty pairId')
        if not isinstance(person_id, str) or not person_id.strip():
            raise ValueError(f'pair {pair_id} needs non-empty personId')
        if pair_id in seen_ids:
            raise ValueError(f'duplicate pairId: {pair_id}')
        seen_ids.add(pair_id)
        completed = row.get('completed')
        comparable = row.get('difficultyComparable')
        if type(completed) is not bool or type(comparable) is not bool:
            raise ValueError(f'pair {pair_id} needs boolean completed and difficultyComparable')
        b, c = row.get('baselineSeconds'), row.get('cutflowSeconds')
        if completed and comparable:
            if (not isinstance(b, (int, float)) or isinstance(b, bool) or b <= 0
                    or not isinstance(c, (int, float)) or isinstance(c, bool) or c < 0):
                raise ValueError(f'completed pair {pair_id} needs baselineSeconds > 0 and cutflowSeconds >= 0')
            ratio = (b - c) / b
            valid.append({'pairId': pair_id, 'personId': person_id,
                          'baselineSeconds': float(b), 'cutflowSeconds': float(c),
                          'savingsRatio': round(ratio, 4), 'synthetic': row.get('synthetic') is True})
        else:
            reasons = []
            if not completed:
                reasons.append('任务未完成（含主动放弃或未导出合格成片）')
            if not comparable:
                reasons.append('两次任务难度不相近')
            for name, v in (('baselineSeconds', b), ('cutflowSeconds', c)):
                if v is not None and (not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0):
                    raise ValueError(f'pair {pair_id} {name} must be a non-negative number or null')
            excluded.append({'pairId': pair_id, 'personId': person_id, 'completed': completed,
                             'difficultyComparable': comparable, 'baselineSeconds': b, 'cutflowSeconds': c,
                             'reasons': reasons})

    # Distinct participants only: one person contributing 5 pairs cannot pass the "5 人配对" target.
    people_counts: dict[str, int] = {}
    for v in valid:
        people_counts[v['personId']] = people_counts.get(v['personId'], 0) + 1
    distinct_people = sorted(people_counts)
    any_synthetic = any(v['synthetic'] for v in valid) or any(
        isinstance(r, dict) and r.get('synthetic') is True for r in pairs)
    med_ratio = statistics.median([v['savingsRatio'] for v in valid]) if valid else None
    all_attempts_rate = (len(valid) / len(pairs)) if pairs else None
    meets_target = bool(len(distinct_people) == TARGET_VALID_PAIRS
                        and len(valid) == TARGET_VALID_PAIRS
                        and med_ratio is not None and med_ratio >= TARGET_SAVINGS_MEDIAN - 1e-9
                        and not any_synthetic
                        and (not official or len(pairs) >= TARGET_VALID_PAIRS))
    return {
        'metricScope': 'paired human active-time savings (B-C)/B, docs/07-delivery.md section 3',
        'targets': {'validPersonPairs': TARGET_VALID_PAIRS, 'medianSavingsRatioAtLeast': TARGET_SAVINGS_MEDIAN},
        'totalAttemptedPairs': len(pairs),
        'validPairs': len(valid),
        'distinctValidPersons': len(distinct_people),
        'excludedOrFailedCount': len(excluded),
        'completionAndComparabilityRate': round(all_attempts_rate, 4) if all_attempts_rate is not None else None,
        'medianSavingsRatio': round(med_ratio, 4) if med_ratio is not None else None,
        'savingsSummary': ({'minRatio': round(min(v['savingsRatio'] for v in valid), 4),
                            'maxRatio': round(max(v['savingsRatio'] for v in valid), 4),
                            'baselineMedianSeconds': round(statistics.median(v['baselineSeconds'] for v in valid), 2),
                            'cutflowMedianSeconds': round(statistics.median(v['cutflowSeconds'] for v in valid), 2)}
                           if valid else None),
        'containsSyntheticRecords': any_synthetic,
        'meetsTarget': meets_target,
        'validPairDetails': valid,
        'excludedOrFailedPairs': excluded,
        'scopeNotice': '仅统计有记录的主动操作耗时（不含机器排队等待）；未完成或难度不相近的配对已单列，未纳入 5 对有效记录。',
    }


def summarize_stage_timelines(records: list[dict], official: bool = False) -> dict:
    """Aggregate the 8 stages of selection-to-first-playable video.

    ``records`` entries:
      {
        "id": "trial-01", "completed": true,
        "stagesMs": {"fileSummary":..., "upload":..., "queue":..., "transcribe":...,
                     "pick":..., "humanReview":..., "preview":..., "export":...},
        "failureReason": null | "...", "synthetic": false
      }
    A stage value may be ``null`` (not recorded / human not timed). ``totalSelectionToFirstPlayableMs``
    is only computed when all 8 stages are present and completed is True; partial sums
    are separately reported under ``partialMachineSubtotalMs`` to avoid disguising partial sums as totals.
    """
    if not isinstance(records, list) or not records:
        raise ValueError('records must be a non-empty list')
    cleaned = []
    for idx, r in enumerate(records):
        if not isinstance(r, dict) or not isinstance(r.get('id'), str) or not r['id']:
            raise ValueError(f'records[{idx}] needs non-empty id')
        completed = r.get('completed')
        if type(completed) is not bool:
            raise ValueError(f'record {r["id"]} needs boolean completed')
        stages_in = r.get('stagesMs') or {}
        if not isinstance(stages_in, dict):
            raise ValueError(f'record {r["id"]} stagesMs must be an object')
        unknown = set(stages_in) - set(STAGE_KEYS)
        if unknown:
            raise ValueError(f'record {r["id"]} has unknown stage keys: {sorted(unknown)}')
        stages = {}
        for k in STAGE_KEYS:
            v = stages_in.get(k)
            if v is not None and (not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0 or not math.isfinite(v)):
                raise ValueError(f'record {r["id"]} stage {k} must be a non-negative finite number or null')
            stages[k] = float(v) if v is not None else None
        failure_reason = r.get('failureReason')
        if not completed:
            failure_reason = str(failure_reason or '未注明失败原因')
        cleaned.append({'id': r['id'], 'completed': completed, 'stagesMs': stages,
                        'failureReason': failure_reason, 'synthetic': r.get('synthetic') is True})

    stage_stats = {}
    for k in STAGE_KEYS:
        vals = [r['stagesMs'][k] for r in cleaned if r['completed'] and r['stagesMs'][k] is not None]
        stage_stats[k] = {**median_nearest_p95(vals), 'labelZh': STAGE_LABELS_ZH[k],
                          'unit': 'ms', 'recordedSamples': len(vals)}

    complete_totals = []
    for r in cleaned:
        if r['completed'] and all(v is not None for v in r['stagesMs'].values()):
            complete_totals.append(sum(r['stagesMs'].values()))
    completed_count = sum(1 for r in cleaned if r['completed'])
    complete_8stage_count = len(complete_totals)
    failures = [{'id': r['id'], 'failureReason': r['failureReason']} for r in cleaned if not r['completed']]
    contains_synthetic = any(r['synthetic'] for r in cleaned)
    official_20_complete = bool(official and complete_8stage_count >= TARGET_TIMED_SAMPLE_SIZE
                                and not contains_synthetic and not failures)
    return {
        'metricScope': 'selection-to-first-playable 8-stage durations (docs/07-delivery.md section 3)',
        'stageOrder': list(STAGE_KEYS),
        'stageDurations': stage_stats,
        'attemptSummary': {
            'totalAttemptsReported': len(cleaned),
            'completedAttempts': completed_count,
            'failedAttempts': len(failures),
            'complete8StageSamples': complete_8stage_count,
            'incompleteStageSamples': completed_count - complete_8stage_count,
            'official20Complete': official_20_complete,
            'containsSyntheticRecords': contains_synthetic,
        },
        'totalSelectionToFirstPlayableMs': median_nearest_p95(complete_totals),
        'failures': failures,
        'missingStageCounts': {k: sum(1 for r in cleaned if r['completed'] and r['stagesMs'][k] is None)
                               for k in STAGE_KEYS},
        'scopeNotice': (
            f'只汇总已完成且 8 个阶段均有实测值的记录计算“选片至首次可播放成片总耗时”（当前 {complete_8stage_count} 个完整样本，'
            f'共报告 {len(cleaned)} 次尝试，其中失败 {len(failures)} 次）；阶段缺失不会按 0 填补。'
            '不足 20 个完整样本或含失败/合成记录时 official20Complete=false。'),
    }


def extract_machine_stage_timelines(jobs_db: Path, limit: int = 200) -> dict:
    """Extract machine-observable stage timings from a LocalJobs SQLite database.

    Only machine stages (queue, transcribe, preview, export) are populated; human-only
    stages (upload wall time across retries not separated from app lifetime, pick,
    humanReview) are set to ``null`` with an explicit note — never guessed.
    """
    import sqlite3
    if not jobs_db.is_file():
        raise ValueError('DATABASE_NOT_FOUND')
    db = sqlite3.connect(f'file:{jobs_db.as_posix()}?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute('SELECT id, kind, state, stage, created, finished_at FROM jobs ORDER BY created DESC LIMIT ?',
                          (limit,)).fetchall()
        events = {}
        for ev in db.execute('SELECT job_id, attempt, stage, entered_at FROM job_stage_events ORDER BY id'):
            events.setdefault((ev['job_id'], ev['attempt']), []).append((ev['stage'], ev['entered_at']))
        attempts = {}
        for a in db.execute('SELECT job_id, attempt, started_at, finished_at FROM job_attempts'):
            attempts.setdefault(a['job_id'], {})[a['attempt']] = (a['started_at'], a['finished_at'])
        records = []
        for j in rows:
            att_list = attempts.get(j['id'], {})
            last_att = max(att_list) if att_list else None
            stages = {k: None for k in STAGE_KEYS}
            # Stages human/client-side only: upload, fileSummary, pick, humanReview stay null.
            # Queue: created -> first attempt started_at (or last attempt started_at).
            first_start = None
            if att_list:
                first_start = min(v[0] for v in att_list.values() if v[0] is not None) if any(v[0] is not None for v in att_list.values()) else None
            if first_start is not None:
                stages['queue'] = max(0, (first_start - j['created']) * 1000)
            elif j['state'] == 'QUEUED':
                stages['queue'] = None
            if j['kind'] == 'analyze':
                bucket_ms = {'transcribe': 0}
                for att, evs in events.items():
                    if att[0] != j['id']:
                        continue
                    for i, (sname, entered) in enumerate(evs):
                        end = evs[i + 1][1] if i + 1 < len(evs) else (att_list.get(att[1], (None, None))[1])
                        if end is None:
                            continue
                        bucket = _MACHINE_BUCKET.get(sname)
                        if bucket == 'transcribe':
                            bucket_ms['transcribe'] += max(0, (end - entered) * 1000)
                if bucket_ms['transcribe'] > 0:
                    stages['transcribe'] = float(bucket_ms['transcribe'])
            elif j['kind'] in ('preview', 'export') and last_att is not None:
                st, fin = att_list.get(last_att, (None, None))
                exec_end = fin if fin is not None else j['finished_at']
                if st is not None and exec_end is not None:
                    stages['preview' if j['kind'] == 'preview' else 'export'] = max(0, (exec_end - st) * 1000)
            records.append({
                'id': j['id'], 'kind': j['kind'], 'completed': j['state'] == 'SUCCEEDED',
                'stagesMs': stages,
                'failureReason': (None if j['state'] == 'SUCCEEDED' else f'任务状态 {j["state"]}（阶段 {j["stage"]}）'),
            })
    finally:
        db.close()
    summary = summarize_stage_timelines(records)
    summary['extractionScope'] = 'machine-stages-only-from-local-jobs-sqlite'
    summary['extractionNotice'] = (
        '仅提取机器可观测的排队/转写/预览/导出耗时；文件摘要(upload/probe 之外)、上传、挑片、人工审片属于人或客户端侧时间，'
        '已从 SQLite 置为 null，需结合人工计时记录后传给 summarize_stage_timelines 才能得到 8 阶段总耗时。')
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    s = sub.add_parser('savings', help='Evaluate 5-person paired active-time savings')
    s.add_argument('--pairs', type=Path, required=True, help='JSON array or {"pairs": [...]} file')
    s.add_argument('--official', action='store_true')
    s.add_argument('--out', type=Path)

    t = sub.add_parser('timeline', help='Summarize 8-stage selection-to-first-playable timings')
    t.add_argument('--records', type=Path, help='JSON array or {"records": [...]} file')
    t.add_argument('--jobs-db', type=Path, help='Read machine stages directly from a LocalJobs DB')
    t.add_argument('--official', action='store_true')
    t.add_argument('--out', type=Path)

    args = parser.parse_args()
    if args.command == 'savings':
        data = json.loads(args.pairs.read_text(encoding='utf-8-sig'))
        pairs = data.get('pairs') if isinstance(data, dict) else data
        result = evaluate_human_savings(pairs, official=args.official)
        failed = not result['meetsTarget'] if args.official else False
    else:
        if bool(args.records) == bool(args.jobs_db):
            raise SystemExit('Provide exactly one of --records or --jobs-db')
        if args.jobs_db:
            result = extract_machine_stage_timelines(args.jobs_db)
        else:
            data = json.loads(args.records.read_text(encoding='utf-8-sig'))
            records = data.get('records') if isinstance(data, dict) else data
            result = summarize_stage_timelines(records, official=args.official)
        failed = bool(args.official and not result['attemptSummary']['official20Complete'])
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if getattr(args, 'out', None):
        args.out.write_text(text, encoding='utf-8')
    print(text)
    if failed:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
