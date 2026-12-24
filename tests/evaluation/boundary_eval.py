"""Sentence-boundary absolute error (median and P95) per docs/07-delivery.md §3.

Two complementary metrics are reported and never mixed:
- matchedBoundaries: absolute error of startMs/endMs of monotonically paired
  reference/hypothesis sentences (pairs matched by text similarity + temporal overlap,
  so split/merged recognizer segments are counted explicitly as unmatched instead of
  being forced into false pairs).
- cutPoints: for every internal reference boundary between consecutive reference
  sentences, the nearest internal cut point of the hypothesis transcript. This
  directly measures how far a "cut at sentence boundary" lands from the human cut,
  independent of how the recognizer grouped sentences.

P95 follows docs/07-delivery.md: ascending rank ceil(0.95 * N).

Truth-source boundary:
- ``truthSource='human'`` (default when reading a manifest with ``humanVerified: true``)
  is the only source eligible for ``officialEligible=true`` (and even then requires
  >=1 successfully evaluated sample, zero failed samples and explicit ``--official``).
- ``--reference-from-audio`` derives energy/silence segments via FFmpeg silencedetect.
  It is a diagnostic proxy (``truthSource='audio-silence-auto'``, ``humanVerified=false``)
  and can NEVER produce ``officialEligible=true``.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import subprocess
from pathlib import Path


def normalize_chars(text: str) -> str:
    return ''.join(ch for ch in str(text or '') if ch.isalnum())


def lcs_length(a: str, b: str) -> int:
    if len(a) > 4000 or len(b) > 4000:
        raise ValueError('Sentence text too long for alignment')
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    for ca in a:
        cur = [0]
        for j, cb in enumerate(b, 1):
            cur.append(prev[j - 1] + 1 if ca == cb else max(prev[j], cur[-1]))
        prev = cur
    return prev[-1]


def text_similarity(a: str, b: str) -> float:
    na, nb = normalize_chars(a), normalize_chars(b)
    if not na or not nb:
        return 0.0
    lcs = lcs_length(na, nb)
    return 2 * lcs / (len(na) + len(nb))


def _validate_sentences(rows, label: str) -> list[dict]:
    if not isinstance(rows, list) or not rows:
        raise ValueError(f'{label} must be a non-empty list of sentences')
    cleaned = []
    prev_end = 0
    for i, item in enumerate(rows):
        if not isinstance(item, dict):
            raise ValueError(f'{label}[{i}] must be an object')
        start, end = item.get('startMs'), item.get('endMs')
        if type(start) is not int or type(end) is not int or start < 0 or end <= start:
            raise ValueError(f'{label}[{i}] has invalid startMs/endMs')
        if start < prev_end:
            raise ValueError(f'{label}[{i}] overlaps or is out of order')
        prev_end = end
        cleaned.append({'index': i, 'startMs': start, 'endMs': end,
                        'text': str(item.get('text', ''))})
    return cleaned


def pair_sentences(reference: list[dict], hypothesis: list[dict]) -> list[tuple[int, int]]:
    """Maximum-weight monotone assignment of reference index to hypothesis index.

    A pair is allowed when normalized text similarity >= 0.34 OR time overlap IoU > 0.25
    with non-zero intersection; weight combines text similarity and overlap. Monotone
    DP prevents crossing assignments (R1-H2 followed by R2-H1).
    """
    n, m = len(reference), len(hypothesis)
    # dp[i][j] = best score pairing among reference[:i] and hypothesis[:j]
    dp = [[0.0] * (m + 1) for _ in range(n + 1)]
    back = [[None] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            r, h = reference[i - 1], hypothesis[j - 1]
            inter = max(0, min(r['endMs'], h['endMs']) - max(r['startMs'], h['startMs']))
            union = max(r['endMs'], h['endMs']) - min(r['startMs'], h['startMs'])
            iou = inter / union if union > 0 else 0.0
            sim = text_similarity(r['text'], h['text'])
            weight = 0.0
            if sim >= 0.34 or iou > 0.25:
                weight = 1.0 + 2.0 * sim + iou
            best = dp[i - 1][j]
            choice = 'skip_r'
            if dp[i][j - 1] > best:
                best = dp[i][j - 1]
                choice = 'skip_h'
            if weight > 0 and dp[i - 1][j - 1] + weight > best + 1e-9:
                best = dp[i - 1][j - 1] + weight
                choice = 'pair'
            dp[i][j] = best
            back[i][j] = (choice, i - 1, j - 1)
    pairs = []
    i, j = n, m
    while i > 0 and j > 0:
        choice, pi, pj = back[i][j]
        if choice == 'pair':
            pairs.append((pi, pj))
            i, j = pi, pj
        elif choice == 'skip_r':
            i = pi
        else:
            j = pj
    pairs.reverse()
    return pairs


def distribution_ms(values: list[float]) -> dict:
    ordered = sorted(values)
    if not ordered:
        return {'count': 0, 'medianMs': None, 'p95Ms': None, 'minMs': None, 'maxMs': None,
                'meanMs': None}
    rank = max(1, math.ceil(0.95 * len(ordered)))
    return {
        'count': len(ordered),
        'medianMs': round(statistics.median(ordered), 2),
        'p95Ms': round(float(ordered[rank - 1]), 2),
        'minMs': round(float(ordered[0]), 2),
        'maxMs': round(float(ordered[-1]), 2),
        'meanMs': round(statistics.mean(ordered), 2),
    }


def evaluate_boundaries(reference_sentences, hypothesis_sentences,
                        truth_source: str = 'human', human_verified: bool = False,
                        official: bool = False) -> dict:
    ref = _validate_sentences(reference_sentences, 'reference')
    hyp = _validate_sentences(hypothesis_sentences, 'hypothesis')
    if truth_source not in ('human', 'audio-silence-auto'):
        raise ValueError('Unsupported truth_source')

    pairs = pair_sentences(ref, hyp)
    matched_start_errors = [abs(hyp[j]['startMs'] - ref[i]['startMs']) for i, j in pairs]
    matched_end_errors = [abs(hyp[j]['endMs'] - ref[i]['endMs']) for i, j in pairs]
    matched_all = matched_start_errors + matched_end_errors

    # Internal reference cut points: midpoint of the silence gap between adjacent reference
    # sentences (equals both endpoints when sentences touch).
    ref_cuts = [(ref[k]['endMs'] + ref[k + 1]['startMs']) // 2 for k in range(len(ref) - 1)]
    # Hypothesis cut points: midpoint between consecutive hypothesis sentences.
    hyp_cuts = [(hyp[k]['endMs'] + hyp[k + 1]['startMs']) // 2 for k in range(len(hyp) - 1)]
    # Tolerance for cut-point matching: half the reference inter-sentence gap or 1.5 s max,
    # so a cut point belonging to a far-away utterance is reported as missing rather than
    # producing a multi-second "error" that hides a segmentation failure.
    cut_rows = []
    used_h = set()
    for idx, t_ref in enumerate(ref_cuts):
        search_window = max(1500, (ref[idx]['endMs'] - ref[idx]['startMs']) // 2)
        best_j, best_err = None, None
        for j, t_h in enumerate(hyp_cuts):
            if j in used_h:
                continue
            err = abs(t_h - t_ref)
            if err <= search_window and (best_err is None or err < best_err):
                best_j, best_err = j, err
        if best_j is not None:
            used_h.add(best_j)
            cut_rows.append({'referenceCutMs': t_ref, 'hypothesisCutMs': hyp_cuts[best_j],
                             'absErrorMs': best_err, 'matched': True})
        else:
            cut_rows.append({'referenceCutMs': t_ref, 'hypothesisCutMs': None,
                             'absErrorMs': None, 'matched': False})
    cut_errors = [r['absErrorMs'] for r in cut_rows if r['matched']]

    official_eligible = bool(official and truth_source == 'human' and human_verified and ref)
    report = {
        'metricScope': 'sentence-boundary-absolute-error (docs/07-delivery.md section 3)',
        'truthSource': truth_source,
        'humanVerified': bool(human_verified),
        'officialRequested': bool(official),
        'officialEligible': official_eligible,
        'officialNotice': (
            '只有 truthSource=human、humanVerified=true、无失败样本且显式 --official 时才具备正式报告资格；'
            '是否通过仍需结合交付计划的人工句界误差门槛与盲评。'
            if official_eligible else
            '非正式结果：自动声学参考或合成输入只用于诊断，不能作为人工句界真值验收结论。'),
        'counts': {
            'referenceSentences': len(ref), 'hypothesisSentences': len(hyp),
            'matchedSentences': len(pairs),
            'unmatchedReferenceSentences': len(ref) - len(pairs),
            'unmatchedHypothesisSentences': len(hyp) - len(pairs),
        },
        'matchedBoundaries': {
            'startAbsError': distribution_ms(matched_start_errors),
            'endAbsError': distribution_ms(matched_end_errors),
            'allBoundaryAbsError': distribution_ms(matched_all),
        },
        'cutPoints': {
            'referenceInternalCuts': len(ref_cuts),
            'matchedCutCount': len(cut_errors),
            'missingCutCount': len(ref_cuts) - len(cut_errors),
            'coverageRate': round(len(cut_errors) / len(ref_cuts), 4) if ref_cuts else None,
            'absError': distribution_ms(cut_errors),
            'rows': cut_rows,
        },
    }
    return report


def reference_from_silence(audio_or_video: Path, noise_db: float = -40.0, min_silence_s: float = 0.35,
                           min_segment_ms: int = 300) -> list[dict]:
    """Derive non-silent intervals from FFmpeg silencedetect (diagnostic proxy, not human truth)."""
    proc = subprocess.run(
        ['ffmpeg', '-hide_banner', '-i', str(audio_or_video), '-af',
         f'silencedetect=noise={noise_db}dB:d={min_silence_s}', '-f', 'null', '-'],
        capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=180, check=True)
    stderr = proc.stderr
    starts = [float(m.group(1)) for m in re.finditer(r'silence_start:\s*([0-9.]+)', stderr)]
    ends = [float(m.group(1)) for m in re.finditer(r'silence_end:\s*([0-9.]+)', stderr)]
    dur_out = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'json', str(audio_or_video)],
        capture_output=True, text=True, encoding='utf-8', check=True, timeout=30).stdout
    total_s = float(json.loads(dur_out)['format']['duration'])
    segments = []
    cursor = 0.0
    for i, s in enumerate(starts):
        if s > cursor + 0.01:
            segments.append((cursor, s))
        if i < len(ends):
            cursor = max(cursor, ends[i])
    if total_s > cursor + 0.01:
        segments.append((cursor, total_s))
    result = []
    for left, right in segments:
        start_ms, end_ms = round(left * 1000), round(right * 1000)
        if end_ms - start_ms >= min_segment_ms:
            result.append({'id': f'r{len(result) + 1}', 'startMs': start_ms, 'endMs': end_ms, 'text': ''})
    return result


def _read_sentences(value, base_dir: Path, label: str):
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        path = (base_dir / value).resolve()
        if not path.is_relative_to(base_dir.resolve()) or not path.is_file():
            raise ValueError(f'{label} path escapes base directory or does not exist')
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        if isinstance(data, dict):
            for key in ('sentences',):
                if isinstance(data.get(key), list):
                    return data[key]
            tr = data.get('transcript')
            if isinstance(tr, dict) and isinstance(tr.get('sentences'), list):
                return tr['sentences']
        return data
    if isinstance(value, dict):
        if isinstance(value.get('sentences'), list):
            return value['sentences']
        tr = value.get('transcript')
        if isinstance(tr, dict) and isinstance(tr.get('sentences'), list):
            return tr['sentences']
    raise ValueError(f'{label} does not contain a sentence list')


def evaluate_manifest(manifest_path: Path, official: bool = False) -> dict:
    manifest_path = manifest_path.resolve()
    manifest = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
    samples = manifest.get('samples') if isinstance(manifest, dict) else None
    if not isinstance(samples, list) or not samples:
        raise ValueError('Manifest must contain a non-empty samples list')
    truth_source = manifest.get('truthSource', 'human')
    human_verified = manifest.get('humanVerified') is True
    items, all_cut_errors, all_m_start, all_m_end = [], [], [], []
    failed = 0
    total_ref_cuts = 0
    for sample in samples:
        sid = sample.get('id') if isinstance(sample, dict) else None
        if not isinstance(sid, str) or not sid:
            raise ValueError('Each sample needs a non-empty id')
        try:
            ref = _read_sentences(sample['reference'], manifest_path.parent, 'reference')
            hyp = _read_sentences(sample['hypothesis'], manifest_path.parent, 'hypothesis')
            r = evaluate_boundaries(ref, hyp, truth_source=truth_source, human_verified=human_verified)
        except Exception as exc:  # noqa: BLE001 - report failed sample explicitly
            failed += 1
            items.append({'id': sid, 'status': 'FAILED', 'errorType': type(exc).__name__})
            continue
        items.append({'id': sid, 'status': 'OK', 'counts': r['counts'],
                      'cutPointsAbsError': r['cutPoints']['absError'],
                      'matchedAllBoundaryAbsError': r['matchedBoundaries']['allBoundaryAbsError'],
                      'cutPointRows': r['cutPoints']['rows']})
        # Pool underlying boundary times across samples for an exact micro-average.
        ref_s = _validate_sentences(ref, 'reference')
        hyp_s = _validate_sentences(hyp, 'hypothesis')
        pairs = pair_sentences(ref_s, hyp_s)
        all_m_start.extend(abs(hyp_s[j]['startMs'] - ref_s[i]['startMs']) for i, j in pairs)
        all_m_end.extend(abs(hyp_s[j]['endMs'] - ref_s[i]['endMs']) for i, j in pairs)
        all_cut_errors.extend(row['absErrorMs'] for row in r['cutPoints']['rows'] if row['matched'])
        total_ref_cuts += r['cutPoints']['referenceInternalCuts']

    official_eligible = bool(official and truth_source == 'human' and human_verified
                             and failed == 0 and items and not any(i['status'] != 'OK' for i in items))
    matched_all = all_m_start + all_m_end
    return {
        'metricScope': 'sentence-boundary-absolute-error (docs/07-delivery.md section 3)',
        'truthSource': truth_source,
        'humanVerified': human_verified,
        'officialRequested': bool(official),
        'officialEligible': official_eligible,
        'summary': {
            'requestedSamples': len(samples),
            'succeededSamples': len(samples) - failed,
            'failedSamples': failed,
            'matchedSentences': sum(i['counts']['matchedSentences'] for i in items if i['status'] == 'OK'),
            'unmatchedReferenceSentences': sum(i['counts']['unmatchedReferenceSentences'] for i in items if i['status'] == 'OK'),
            'cutPoints': {
                'referenceInternalCuts': total_ref_cuts,
                'matchedCutCount': len(all_cut_errors),
                'missingCutCount': total_ref_cuts - len(all_cut_errors),
                'coverageRate': (round(len(all_cut_errors) / total_ref_cuts, 4) if total_ref_cuts else None),
                'absError': distribution_ms(all_cut_errors),
            },
            'matchedBoundaries': {
                'startAbsError': distribution_ms(all_m_start),
                'endAbsError': distribution_ms(all_m_end),
                'allBoundaryAbsError': distribution_ms(matched_all),
            },
        },
        'samples': items,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    one = sub.add_parser('compare', help='Compare two sentence JSON files (or analysis JSON)')
    one.add_argument('--reference', type=Path, required=True)
    one.add_argument('--hypothesis', type=Path, required=True)
    one.add_argument('--truth-source', choices=['human', 'audio-silence-auto'], default='human')
    one.add_argument('--human-verified', action='store_true')
    one.add_argument('--official', action='store_true')

    ref_audio = sub.add_parser('from-audio', help='Diagnostic: derive reference intervals from silence gaps')
    ref_audio.add_argument('--audio', type=Path, required=True)
    ref_audio.add_argument('--hypothesis', type=Path, required=True)
    ref_audio.add_argument('--noise-db', type=float, default=-40.0)
    ref_audio.add_argument('--min-silence-s', type=float, default=0.35)

    batch = sub.add_parser('batch', help='Evaluate a manifest of reference/hypothesis pairs')
    batch.add_argument('--manifest', type=Path, required=True)
    batch.add_argument('--official', action='store_true')
    batch.add_argument('--out', type=Path)

    args = parser.parse_args()
    if args.command == 'compare':
        base = args.reference.resolve().parent
        ref = _read_sentences(json.loads(args.reference.read_text(encoding='utf-8-sig')),
                              base, 'reference')
        hyp = _read_sentences(json.loads(args.hypothesis.read_text(encoding='utf-8-sig')),
                              args.hypothesis.resolve().parent, 'hypothesis')
        result = evaluate_boundaries(ref, hyp, truth_source=args.truth_source,
                                     human_verified=args.human_verified, official=args.official)
    elif args.command == 'from-audio':
        ref = reference_from_silence(args.audio, args.noise_db, args.min_silence_s)
        hyp = _read_sentences(json.loads(args.hypothesis.read_text(encoding='utf-8-sig')),
                              args.hypothesis.resolve().parent, 'hypothesis')
        result = evaluate_boundaries(ref, hyp, truth_source='audio-silence-auto',
                                     human_verified=False, official=False)
    else:
        result = evaluate_manifest(args.manifest, official=args.official)
        if args.out:
            args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command == 'batch':
        if result['summary']['failedSamples'] or (args.official and not result['officialEligible']):
            raise SystemExit(1)


if __name__ == '__main__':
    main()
