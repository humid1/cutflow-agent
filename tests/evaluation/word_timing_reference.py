"""Compare conservatively aligned ASR word spans to human-calibrated character times."""
from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import unicodedata
from pathlib import Path


def normalize(text: str) -> str:
    return ''.join(c for c in unicodedata.normalize('NFKC', text).casefold() if c.isalnum())


def unique_lcs_pairs(reference: str, hypothesis: str) -> dict[int, int]:
    """Return hypothesis-to-reference matches present in every optimal LCS alignment."""
    m, n = len(hypothesis), len(reference)
    if m > 5_000 or n > 5_000 or m * n > 1_000_000:
        raise ValueError('Alignment exceeds the supported size')
    forward = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(m):
        for j in range(n):
            forward[i + 1][j + 1] = (forward[i][j] + 1 if hypothesis[i] == reference[j]
                                     else max(forward[i][j + 1], forward[i + 1][j]))
    backward = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(m - 1, -1, -1):
        for j in range(n - 1, -1, -1):
            backward[i][j] = (backward[i + 1][j + 1] + 1 if hypothesis[i] == reference[j]
                              else max(backward[i + 1][j], backward[i][j + 1]))
    best = forward[m][n]
    pairs = {}
    for i in range(m):
        if any(forward[i][j] + backward[i + 1][j] == best for j in range(n + 1)):
            continue
        matches = [j for j in range(n) if hypothesis[i] == reference[j]
                   and forward[i][j] + 1 + backward[i + 1][j + 1] == best]
        if len(matches) == 1:
            pairs[i] = matches[0]
    return pairs


def compare(reference: list[dict], segments, duration: float, alignment: str = 'exact',
            *, errors: list[tuple[float, float]] | None = None) -> dict:
    """Compare exact text or uniquely anchored spans; never infer time inside a word."""
    if alignment not in ('exact', 'unique'):
        raise ValueError('Unsupported alignment mode')
    if not math.isfinite(duration) or duration <= 0 or not reference:
        raise ValueError('Invalid reference duration or empty reference')
    previous_reference_end = 0.0
    chars = []
    for entry in reference:
        text = normalize(entry['word'])
        start, end = float(entry['start']), float(entry['end'])
        if (len(text) != 1 or not math.isfinite(start) or not math.isfinite(end)
                or start < previous_reference_end or end <= start or end > duration):
            raise ValueError('Invalid reference character or time')
        chars.append(text)
        previous_reference_end = end
    segments = list(segments)
    timed_words = [(segment, word) for segment in segments for word in (segment.words or [])]
    hypothesis = ''.join(normalize(word.word) for _, word in timed_words)
    observed_tokens = sum(bool(normalize(word.word)) for _, word in timed_words)
    missing_word_segments = sum(not segment.words for segment in segments)
    text_consistent = all(segment.words and
        normalize(segment.text) == ''.join(normalize(word.word) for word in segment.words)
        for segment in segments)
    exact = bool(segments) and bool(text_consistent) and hypothesis == ''.join(chars)
    result = {'reference_units': len(chars), 'hypothesis_units': len(hypothesis),
              'observed_tokens': observed_tokens, 'missing_word_segments': missing_word_segments,
              'exact_normalized_text': exact, 'compared_tokens': 0, 'invalid_tokens': None,
              'unaligned_tokens': None, 'aligned_units': 0, 'alignment': alignment,
              'mean_start_error_ms': None, 'mean_end_error_ms': None}
    if not segments or not text_consistent or (alignment == 'exact' and not exact):
        return result
    pairs = ({i: i for i in range(len(hypothesis))} if exact else
             unique_lcs_pairs(''.join(chars), hypothesis))
    result['aligned_units'] = len(pairs)
    result['invalid_tokens'] = 0
    result['unaligned_tokens'] = 0
    starts, ends = [], []
    position, previous_end = 0, 0.0
    for segment, word in timed_words:
        length = len(normalize(word.word))
        if not length:
            continue
        mapped = [pairs.get(index) for index in range(position, position + length)]
        start, end = float(word.start), float(word.end)
        valid = (math.isfinite(start) and math.isfinite(end) and start >= previous_end and end > start
                 and start >= segment.start and end <= segment.end and end <= duration
                 and position + length <= len(hypothesis))
        if not valid:
            result['invalid_tokens'] += 1
        elif (None in mapped or mapped != list(range(mapped[0], mapped[0] + length))):
            result['unaligned_tokens'] += 1
        else:
            start_error = abs(start - float(reference[mapped[0]]['start'])) * 1000
            end_error = abs(end - float(reference[mapped[-1]]['end'])) * 1000
            if not math.isfinite(start_error) or not math.isfinite(end_error):
                result['invalid_tokens'] += 1
            else:
                starts.append(start_error)
                ends.append(end_error)
                if errors is not None:
                    errors.append((start_error, end_error))
        if math.isfinite(end):
            previous_end = max(previous_end, end)
        position += length
    result['compared_tokens'] = len(starts)
    if starts:
        result['mean_start_error_ms'] = round(statistics.mean(starts), 1)
        result['mean_end_error_ms'] = round(statistics.mean(ends), 1)
    return result


def summarize_batch(results: list[dict], errors: list[tuple[float, float]], requested_samples: int | None = None) -> dict:
    """Aggregate only compared token errors; retain coverage and unavailable counts."""
    successful = [item for item in results if item.get('status') != 'failed']
    requested = len(results) if requested_samples is None else requested_samples
    if requested < len(results):
        raise ValueError('Requested sample count is less than attempted count')
    compared = sum(item['compared_tokens'] for item in successful)
    if compared != len(errors):
        raise ValueError('Compared token count does not match error count')

    def distribution(values: list[float]) -> dict | None:
        if not values:
            return None
        ordered = sorted(values)
        return {'median_ms': round(statistics.median(ordered), 1),
                'p95_nearest_rank_ms': round(ordered[math.ceil(.95 * len(ordered)) - 1], 1)}

    return {'type': 'summary', 'samples': len(results), 'requested_samples': requested,
            'successful_samples': len(successful), 'failed_samples': len(results) - len(successful),
            'not_attempted_samples': requested - len(results),
            'exact_samples': sum(item['exact_normalized_text'] for item in successful),
            'unassessed_samples': sum(item['invalid_tokens'] is None for item in successful),
            'samples_without_compared_tokens': sum(item['compared_tokens'] == 0 for item in successful),
            'observed_tokens': sum(item['observed_tokens'] for item in successful),
            'unassessed_observed_tokens': sum(item['observed_tokens'] for item in successful if item['invalid_tokens'] is None),
            'missing_word_segments': sum(item['missing_word_segments'] for item in successful),
            'compared_tokens': compared,
            'invalid_tokens': sum(item['invalid_tokens'] or 0 for item in successful),
            'unaligned_tokens': sum(item['unaligned_tokens'] or 0 for item in successful),
            'start_error': distribution([item[0] for item in errors]),
            'end_error': distribution([item[1] for item in errors])}


def evaluate_sample(row: dict, audio_dir: Path, recognize, alignment: str) -> tuple[dict, list[tuple[float, float]]]:
    """Return a generic failure code without exposing source data or partial metrics."""
    if not isinstance(row, dict):
        return {'status': 'failed', 'code': 'INVALID_RECORD'}, []
    path = row.get('audio_path')
    if not isinstance(path, str) or not re.fullmatch(r'wavs-zh/[A-Za-z0-9_.-]+\.wav', path):
        return {'status': 'failed', 'code': 'INVALID_AUDIO_PATH'}, []
    try:
        root = audio_dir.resolve()
        file = (root / path.removeprefix('wavs-zh/')).resolve()
        if not file.is_relative_to(root) or not file.is_file():
            return {'status': 'failed', 'code': 'AUDIO_UNAVAILABLE'}, []
    except OSError:
        return {'status': 'failed', 'code': 'AUDIO_UNAVAILABLE'}, []
    try:
        duration = float(row['duration'])
        reference = row['mfa_words']
        compare(reference, [], duration, alignment)
    except (KeyError, ValueError, TypeError, OverflowError, AttributeError):
        return {'status': 'failed', 'code': 'INVALID_REFERENCE'}, []
    try:
        segments = list(recognize(file))
    except Exception:
        return {'status': 'failed', 'code': 'INFERENCE_FAILED'}, []
    if not segments:
        return {'status': 'failed', 'code': 'NO_SPEECH'}, []
    sample_errors: list[tuple[float, float]] = []
    try:
        result = compare(reference, segments, duration, alignment, errors=sample_errors)
    except (ValueError, TypeError, OverflowError, KeyError, AttributeError):
        return {'status': 'failed', 'code': 'COMPARISON_FAILED'}, []
    result['status'] = 'ok'
    return result, sample_errors


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True, help='Human-calibrated WordVoice JSONL')
    parser.add_argument('--audio-dir', type=Path, required=True, help='Directory containing selected WAV files')
    parser.add_argument('--model', type=Path, required=True, help='Existing local faster-whisper model')
    parser.add_argument('--limit', type=int, required=True, help='Number of initial samples to evaluate (1–200)')
    parser.add_argument('--alignment', choices=('exact', 'unique'), default='exact',
                        help='Require full text equality (default) or use unambiguous LCS matches')
    parser.add_argument('--summary', action='store_true', help='Append aggregate coverage and token error distribution')
    parser.add_argument('--continue-on-error', action='store_true', help='Evaluate remaining samples after a failure; exit nonzero if any failed')
    args = parser.parse_args()
    if not 1 <= args.limit <= 200 or not args.manifest.is_file() or not args.audio_dir.is_dir() or not args.model.is_dir():
        parser.error('A manifest, audio directory, local model and limit of 1–200 are required')
    with args.manifest.open(encoding='utf-8') as handle:
        rows = [json.loads(line) for _, line in zip(range(args.limit), handle)]
    if len(rows) != args.limit:
        parser.error('Manifest contains fewer samples than requested')
    from faster_whisper import WhisperModel

    model = WhisperModel(str(args.model.resolve()), device='cpu', compute_type='int8', local_files_only=True)
    results, errors = [], []
    def recognize(path):
        return model.transcribe(str(path), language='zh', vad_filter=True, word_timestamps=True)[0]

    for index, row in enumerate(rows, 1):
        result, sample_errors = evaluate_sample(row, args.audio_dir, recognize, args.alignment)
        result['sample'] = index
        results.append(result)
        errors.extend(sample_errors)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        if result['status'] == 'failed' and not args.continue_on_error:
            break
    if args.summary:
        summary = summarize_batch(results, errors, requested_samples=len(rows))
        summary['alignment'] = args.alignment
        print(json.dumps(summary, ensure_ascii=False), flush=True)
    if any(result['status'] == 'failed' for result in results):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
