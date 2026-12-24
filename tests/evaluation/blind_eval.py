"""Double-blind reviewer packet generation, validation and adjudication scoring.

Implements the protocol in docs/07-delivery.md section 3:
- Frozen authorized sample manifest (official runs require 20 samples).
- Method names ("arms") are hidden from raters; item order is shuffled per rater.
- Two raters independently rate onTopic / complete / faithful / usable / reversal.
- Disagreements require an explicit adjudication record before scoring completes.
- Targets: selection usability >= 80% (>=16/20), severe meaning reversals == 0.

This tool only computes metrics from human-submitted rating sheets. Running its
self-tests or scoring synthetic sheets NEVER constitutes real quality acceptance.
"""
from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

RATING_FIELDS = ('onTopic', 'complete', 'faithful', 'usable', 'reversal')
USAGE_FIELDS = ('onTopic', 'complete', 'faithful', 'usable')
TARGET_USABILITY_RATE = 0.80
OFFICIAL_SAMPLE_COUNT = 20
MAX_SAMPLE_COUNT = 1000


def _check_int_ms(value, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f'{name} must be a non-negative integer (ms)')
    return value


def _validate_interval(obj: dict, name: str) -> tuple[int, int]:
    if not isinstance(obj, dict):
        raise ValueError(f'{name} must be an object with inMs/outMs')
    start, end = _check_int_ms(obj.get('inMs'), f'{name}.inMs'), _check_int_ms(obj.get('outMs'), f'{name}.outMs')
    if end <= start:
        raise ValueError(f'{name}.outMs must exceed inMs')
    return start, end


def load_sentences(manifest_dir: Path, sample: dict) -> list[dict]:
    if 'sentences' in sample:
        raw = sample['sentences']
    elif isinstance(sample.get('sentencesPath'), str):
        rel = Path(sample['sentencesPath'])
        path = (manifest_dir / rel).resolve()
        if manifest_dir.resolve() not in path.parents or rel.is_absolute():
            raise ValueError('sentencesPath must stay inside the manifest directory')
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        if isinstance(data, dict) and isinstance(data.get('transcript'), dict):
            raw = data['transcript'].get('sentences')
        elif isinstance(data, dict):
            raw = data.get('sentences')
        else:
            raw = None
    else:
        raise ValueError('sample needs sentences or sentencesPath')
    if not isinstance(raw, list) or not 1 <= len(raw) <= 5000:
        raise ValueError('sentences must be a non-empty list')
    normalized = []
    seen = set()
    previous_end = 0
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError('each sentence must be an object')
        sid = item.get('id', f's{index + 1}')
        text = item.get('text')
        start, end = _check_int_ms(item.get('startMs'), 'startMs'), _check_int_ms(item.get('endMs'), 'endMs')
        if (not isinstance(sid, str) or not sid or sid in seen or end <= start or start < previous_end
                or not isinstance(text, str) or not text.strip()):
            raise ValueError('sentences need unique ids, non-overlapping positive times and non-empty text')
        seen.add(sid)
        previous_end = end
        normalized.append({'id': sid, 'startMs': start, 'endMs': end, 'text': text})
    return normalized


def reference_intervals(sample: dict) -> list[tuple[int, int]]:
    raw = sample.get('reference')
    if isinstance(raw, dict):
        return [_validate_interval(raw, 'reference')]
    if isinstance(raw, list) and raw:
        return [_validate_interval(item, 'reference[]') for item in raw]
    raise ValueError('reference must be {inMs, outMs} or a non-empty list of intervals')


def validate_manifest(manifest: dict, manifest_dir: Path, min_samples: int = OFFICIAL_SAMPLE_COUNT) -> dict:
    if not isinstance(manifest, dict) or not isinstance(manifest.get('samples'), list):
        raise ValueError('manifest must be an object with a samples array')
    samples = manifest['samples']
    if not isinstance(min_samples, int) or min_samples < 1 or not min_samples <= len(samples) <= MAX_SAMPLE_COUNT:
        raise ValueError(f'manifest needs at least {min_samples} samples (got {len(samples)})')
    ids = set()
    arm_names = None
    prepared = []
    for sample in samples:
        if not isinstance(sample, dict):
            raise ValueError('each sample must be an object')
        sid = sample.get('id')
        if not isinstance(sid, str) or not sid.strip() or len(sid) > 100 or sid in ids:
            raise ValueError('each sample needs a unique non-empty id up to 100 chars')
        ids.add(sid)
        topic = sample.get('topic')
        if not isinstance(topic, str) or not topic.strip() or len(topic) > 200:
            raise ValueError(f'{sid}: topic must be a non-empty string up to 200 chars')
        target_sec = sample.get('targetSec', 45)
        if target_sec not in (30, 45, 60):
            raise ValueError(f'{sid}: targetSec must be 30, 45 or 60')
        keyword = sample.get('requiredKeyword', '')
        if not isinstance(keyword, str) or len(keyword) > 200:
            raise ValueError(f'{sid}: requiredKeyword must be a string up to 200 chars')
        sentences = load_sentences(manifest_dir, sample)
        sentence_ids = {s['id'] for s in sentences}
        max_end = max(s['endMs'] for s in sentences)
        refs = reference_intervals(sample)
        for start, end in refs:
            if end > max_end and not sample.get('durationMs'):
                raise ValueError(f'{sid}: reference interval exceeds transcript end')
            duration_ms = _check_int_ms(sample.get('durationMs', max_end), 'durationMs')
            if end > duration_ms:
                raise ValueError(f'{sid}: reference interval exceeds durationMs')
        arms = sample.get('arms')
        if not isinstance(arms, dict) or len(arms) < 1 or len(arms) > 6:
            raise ValueError(f'{sid}: arms must be an object with 1 to 6 method arms')
        current_arm_names = set(arms.keys())
        if arm_names is None:
            arm_names = current_arm_names
        elif arm_names != current_arm_names:
            raise ValueError(f'{sid}: every sample must define the same set of method arms')
        clean_arms = {}
        for arm, candidates in arms.items():
            if not isinstance(arm, str) or not arm.strip() or len(arm) > 100:
                raise ValueError('arm names must be non-empty strings up to 100 chars')
            if not isinstance(candidates, list) or not 1 <= len(candidates) <= 20:
                raise ValueError(f'{sid}/{arm}: candidates must contain 1 to 20 items')
            clean_candidates = []
            for c_index, cand in enumerate(candidates):
                if not isinstance(cand, dict):
                    raise ValueError(f'{sid}/{arm}: candidate {c_index} must be an object')
                start, end = _validate_interval(cand, f'{sid}/{arm}[{c_index}]')
                first, last = cand.get('firstSentenceId'), cand.get('lastSentenceId')
                if first is not None and (first not in sentence_ids or last not in sentence_ids):
                    raise ValueError(f'{sid}/{arm}[{c_index}]: sentence id not in transcript')
                clean_candidates.append({
                    'firstSentenceId': first, 'lastSentenceId': last,
                    'inMs': start, 'outMs': end,
                })
            clean_arms[arm] = clean_candidates
        media_path = None
        if sample.get('mediaPath') is not None:
            rel = sample['mediaPath']
            if not isinstance(rel, str) or Path(rel).is_absolute() or '..' in Path(rel).parts:
                raise ValueError(f'{sid}: mediaPath must be a relative path without ..')
            media_path = rel
        prepared.append({
            'id': sid, 'topic': topic, 'targetSec': target_sec, 'requiredKeyword': keyword,
            'sentences': sentences, 'reference': refs, 'arms': clean_arms, 'mediaPath': media_path,
        })
    return {'samples': prepared, 'arms': sorted(arm_names)}


def read_manifest(path: Path, min_samples: int = OFFICIAL_SAMPLE_COUNT) -> dict:
    manifest = json.loads(path.read_text(encoding='utf-8-sig'))
    return validate_manifest(manifest, path.resolve().parent, min_samples=min_samples)


def candidate_view(candidate: dict, sentences: list[dict], rank: int) -> dict:
    text_parts = []
    ids = []
    for sentence in sentences:
        if sentence['endMs'] <= candidate['inMs'] or sentence['startMs'] >= candidate['outMs']:
            continue
        text_parts.append(sentence['text'])
        ids.append(sentence['id'])
    return {
        'candidateRank': rank, 'inMs': candidate['inMs'], 'outMs': candidate['outMs'],
        'durationMs': candidate['outMs'] - candidate['inMs'],
        'sentenceIds': ids, 'text': ''.join(text_parts),
    }


def create_packets(manifest_path: Path, out_dir: Path, raters: list[str] | tuple = ('raterA', 'raterB'),
                   seed: int | None = None, min_samples: int = OFFICIAL_SAMPLE_COUNT) -> dict:
    if not isinstance(raters, (list, tuple)) or len(raters) != 2 or any(not str(r).strip() for r in raters) or raters[0] == raters[1]:
        raise ValueError('Exactly two distinct non-empty rater identifiers are required')
    data = read_manifest(manifest_path, min_samples=min_samples)
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed) if seed is not None else random.Random()
    key = {}
    used_tokens = set()

    def token() -> str:
        while True:
            value = f'{rng.getrandbits(48):012x}'
            if value not in used_tokens:
                used_tokens.add(value)
                return value

    per_rater_items = {rater: [] for rater in raters}
    for sample in data['samples']:
        for arm in data['arms']:
            blind_id = token()
            key[blind_id] = {'sampleId': sample['id'], 'arm': arm}
            candidates = [candidate_view(c, sample['sentences'], rank)
                          for rank, c in enumerate(sample['arms'][arm], start=1)]
            for rater in raters:
                per_rater_items[rater].append({
                    'blindId': blind_id, 'sampleId': sample['id'], 'topic': sample['topic'],
                    'targetSec': sample['targetSec'], 'requiredKeyword': sample['requiredKeyword'],
                    'mediaPath': sample['mediaPath'], 'candidates': candidates,
                })
    sheets = []
    for rater in raters:
        items = list(per_rater_items[rater])
        random.Random(rng.getrandbits(64)).shuffle(items)
        sheet = {
            'formatVersion': 1, 'raterId': rater,
            'instructions': ('请独立审片（可对同一样品回听原声），在看不到方法名称的前提下逐条判断：'
                             'onTopic=切题, complete=前提与结论完整, faithful=保留原意无漏掉关键限制, '
                             'usable=切点可用（最多只需校字幕）, reversal=是否造成严重原意反转。'
                             '请把每项评分填入 scores 对应 blindId 下相同顺序的 candidates 数组。'),
            'schema': {field: 'boolean' for field in RATING_FIELDS},
            'items': items, 'scores': {},
        }
        path = out_dir / f'rater_{rater}.json'
        path.write_text(json.dumps(sheet, ensure_ascii=False, indent=2), encoding='utf-8')
        sheets.append(str(path))
    key_path = out_dir / 'unblind_key.json'
    key_path.write_text(json.dumps({'formatVersion': 1, 'arms': data['arms'], 'blinding': key},
                                  ensure_ascii=False, indent=2), encoding='utf-8')
    return {'outDir': str(out_dir), 'raterSheets': sheets, 'keyFile': str(key_path),
            'blindItemCount': len(key), 'sampleCount': len(data['samples']), 'arms': data['arms'],
            'note': 'unblind_key.json 含方法名称映射，双人评分与裁决提交前不得发给审片人。'}


def _valid_rating(item) -> bool:
    return isinstance(item, dict) and all(type(item.get(field)) is bool for field in RATING_FIELDS)


def _is_usable(rating: dict) -> bool:
    return all(rating[field] for field in USAGE_FIELDS)


def score_sheets(manifest_path: Path, key_path: Path, rater_score_paths: list[Path],
                 adjudication_path: Path | None = None, official: bool = True) -> dict:
    min_samples = OFFICIAL_SAMPLE_COUNT if official else 1
    manifest_data = read_manifest(manifest_path, min_samples=min_samples)
    key_data = json.loads(key_path.read_text(encoding='utf-8-sig'))
    blinding = key_data.get('blinding') if isinstance(key_data, dict) else None
    if not isinstance(blinding, dict) or not blinding:
        raise ValueError('Invalid unblinding key file')
    by_id = {sample['id']: sample for sample in manifest_data['samples']}
    expected_counts = {}
    for blind_id, meta in blinding.items():
        sample = by_id.get(meta.get('sampleId')) if isinstance(meta, dict) else None
        if sample is None or meta.get('arm') not in sample['arms']:
            raise ValueError(f'Key entry {blind_id} does not match the manifest')
        expected_counts[blind_id] = len(sample['arms'][meta['arm']])

    if not isinstance(rater_score_paths, (list, tuple)) or len(rater_score_paths) != 2:
        raise ValueError('Provide exactly two rater score sheets')
    raters = []
    rater_ids = set()
    for path in rater_score_paths:
        payload = json.loads(path.read_text(encoding='utf-8-sig'))
        if not isinstance(payload, dict) or not str(payload.get('raterId', '')).strip():
            raise ValueError('Each score file needs raterId')
        rid = str(payload['raterId'])
        if rid in rater_ids:
            raise ValueError('The two score files must come from two different raters')
        rater_ids.add(rid)
        scores = payload.get('scores') if isinstance(payload.get('scores'), dict) else payload.get('items')
        if not isinstance(scores, dict):
            raise ValueError('Each score file needs a scores object keyed by blindId')
        raters.append((rid, scores))

    adjudication = {}
    if adjudication_path is not None:
        raw_adj = json.loads(adjudication_path.read_text(encoding='utf-8-sig'))
        adjudication = raw_adj.get('adjudications', raw_adj) if isinstance(raw_adj, dict) else {}
        if not isinstance(adjudication, dict):
            raise ValueError('adjudication file must be an object or contain adjudications')

    missing = []
    disagreements = []
    unresolved = []
    resolved = []
    final = {}
    for blind_id, count in expected_counts.items():
        rating_lists = []
        for rid, scores in raters:
            entry = scores.get(blind_id)
            cand_scores = entry.get('candidates') if isinstance(entry, dict) else entry
            if (not isinstance(cand_scores, list) or len(cand_scores) != count
                    or not all(_valid_rating(item) for item in cand_scores)):
                missing.append({'raterId': rid, 'blindId': blind_id})
                cand_scores = None
            rating_lists.append(cand_scores)
        final[blind_id] = []
        for index in range(count):
            key = f'{blind_id}:{index}'
            a = rating_lists[0][index] if rating_lists[0] is not None else None
            b = rating_lists[1][index] if rating_lists[1] is not None else None
            if a is None or b is None:
                unresolved.append(key)
                final[blind_id].append(None)
                continue
            tuple_a = tuple(a[field] for field in RATING_FIELDS)
            tuple_b = tuple(b[field] for field in RATING_FIELDS)
            if tuple_a == tuple_b:
                final[blind_id].append(a)
            else:
                adj = adjudication.get(key)
                item = {'blindId': blind_id, 'candidateIndex': index, 'key': key}
                disagreements.append(item)
                if _valid_rating(adj):
                    final[blind_id].append(adj)
                    resolved.append(key)
                else:
                    unresolved.append(key)
                    final[blind_id].append(None)

    arms_out = {}
    for arm in manifest_data['arms']:
        arms_out[arm] = {'usableSamples': 0, 'sampleCount': len(by_id), 'sampleResults': [],
                         'totalCandidates': 0, 'usableCandidates': 0, 'severeReversals': 0,
                         'scoredCandidates': 0}
    for sample in manifest_data['samples']:
        for arm in manifest_data['arms']:
            blind_ids = [bid for bid, meta in blinding.items()
                         if meta['sampleId'] == sample['id'] and meta['arm'] == arm]
            if len(blind_ids) != 1:
                raise ValueError(f'Expected exactly one blind item per sample/arm ({sample["id"]}, {arm})')
            ratings = final[blind_ids[0]]
            bucket = arms_out[arm]
            sample_usable = False
            has_unscored = False
            for rating in ratings:
                bucket['totalCandidates'] += 1
                if rating is None:
                    has_unscored = True
                    continue
                bucket['scoredCandidates'] += 1
                usable = _is_usable(rating)
                if usable:
                    bucket['usableCandidates'] += 1
                    sample_usable = True
                if rating['reversal']:
                    bucket['severeReversals'] += 1
            if sample_usable:
                bucket['usableSamples'] += 1
            bucket['sampleResults'].append({
                'sampleId': sample['id'], 'usable': sample_usable,
                'hasUnscoredCandidates': has_unscored,
            })

    sample_count = len(by_id)
    complete = not missing and not unresolved
    summary_arms = {}
    for arm, bucket in arms_out.items():
        rate = bucket['usableSamples'] / sample_count if sample_count else None
        meets = bool(complete and official and sample_count >= OFFICIAL_SAMPLE_COUNT
                     and rate is not None and rate >= TARGET_USABILITY_RATE
                     and bucket['severeReversals'] == 0)
        summary_arms[arm] = {
            'usableSamples': bucket['usableSamples'], 'sampleCount': sample_count,
            'selectionUsabilityRate': rate,
            'candidateUsabilityRate': (bucket['usableCandidates'] / bucket['scoredCandidates']
                                       if bucket['scoredCandidates'] else None),
            'scoredCandidates': bucket['scoredCandidates'], 'totalCandidates': bucket['totalCandidates'],
            'severeReversals': bucket['severeReversals'],
            'meetsTargets': meets, 'samples': bucket['sampleResults'],
        }
    return {
        'official': official, 'sampleCount': sample_count, 'complete': complete,
        'missingRatingsCount': len(missing), 'missingRatings': missing[:100],
        'disagreementCount': len(disagreements), 'resolvedDisagreements': len(resolved),
        'unresolvedDisagreements': len(unresolved), 'unresolvedKeys': unresolved[:100],
        'arms': summary_arms,
        'targets': {'selectionUsabilityRate': TARGET_USABILITY_RATE, 'severeReversals': 0,
                    'requiredOfficialSamples': OFFICIAL_SAMPLE_COUNT},
        'scopeNotice': ('指标仅反映所提交人工评分表与裁决的计算结果；只有 official=true、样本为预先冻结的 '
                        '20 条授权自然口播且评分为真人独立完成时，才可作为盲评验收证据。'),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    check = sub.add_parser('check', help='Validate a manifest for official (20) or dry-run use')
    check.add_argument('--manifest', type=Path, required=True)
    check.add_argument('--min-samples', type=int, default=OFFICIAL_SAMPLE_COUNT)

    pack = sub.add_parser('pack', help='Generate blinded rater sheets and a separate unblind key')
    pack.add_argument('--manifest', type=Path, required=True)
    pack.add_argument('--out-dir', type=Path, required=True)
    pack.add_argument('--raters', type=str, default='raterA,raterB', help='Two comma-separated rater ids')
    pack.add_argument('--seed', type=int, default=None, help='Optional random seed (testing/reproducibility)')
    pack.add_argument('--min-samples', type=int, default=OFFICIAL_SAMPLE_COUNT)

    score = sub.add_parser('score', help='Aggregate two rater sheets with optional adjudication')
    score.add_argument('--manifest', type=Path, required=True)
    score.add_argument('--key', type=Path, required=True)
    score.add_argument('--scores', type=Path, nargs=2, required=True)
    score.add_argument('--adjudication', type=Path, default=None)
    score.add_argument('--dry-run', action='store_true', help='Allow fewer than 20 samples (never official)')

    args = parser.parse_args()
    if args.command == 'check':
        data = read_manifest(args.manifest, min_samples=args.min_samples)
        result = {'ok': True, 'sampleCount': len(data['samples']), 'arms': data['arms'],
                  'officialSampleCount': len(data['samples']) >= OFFICIAL_SAMPLE_COUNT}
    elif args.command == 'pack':
        raters = [part.strip() for part in args.raters.split(',') if part.strip()]
        result = create_packets(args.manifest, args.out_dir, raters=raters, seed=args.seed,
                                min_samples=args.min_samples)
    else:
        result = score_sheets(args.manifest, args.key, args.scores, args.adjudication,
                              official=not args.dry_run)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command == 'score' and args.dry_run is False and (not result['complete'] or not all(
            arm['meetsTargets'] for arm in result['arms'].values())):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
