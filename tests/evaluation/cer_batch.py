"""Evaluate aligned transcript pairs locally and report failed samples explicitly."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from cer import analysis_text, calculate

MAX_SAMPLES = 1000


def evaluate(manifest_path: Path) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
    samples = manifest.get('samples') if isinstance(manifest, dict) else None
    if not isinstance(samples, list) or not 1 <= len(samples) <= MAX_SAMPLES:
        raise ValueError('Manifest must contain between 1 and 1000 samples')
    identifiers = set()
    for sample in samples:
        if (not isinstance(sample, dict) or not isinstance(sample.get('id'), str) or
                not sample['id'].strip() or len(sample['id']) > 100 or sample['id'] in identifiers or
                not isinstance(sample.get('reference'), str) or not sample['reference'] or
                not isinstance(sample.get('hypothesis'), str) or not sample['hypothesis'] or
                sample.get('hypothesisFormat', 'text') not in ('text', 'analysis-json')):
            raise ValueError('Each sample needs a unique id, reference, hypothesis and valid format')
        identifiers.add(sample['id'])
    output = []
    totals = {key: 0 for key in ('referenceCharacters', 'hypothesisCharacters', 'substitutions', 'deletions', 'insertions', 'errors')}
    for sample in samples:
        try:
            reference_path = manifest_path.parent / sample['reference']
            hypothesis_path = manifest_path.parent / sample['hypothesis']
            reference = reference_path.read_text(encoding='utf-8-sig')
            hypothesis = (analysis_text(hypothesis_path) if sample.get('hypothesisFormat') == 'analysis-json'
                          else hypothesis_path.read_text(encoding='utf-8-sig'))
            result = calculate(reference, hypothesis)
        except (OSError, UnicodeError, ValueError, TypeError):
            output.append({'id': sample['id'], 'status': 'FAILED', 'error': 'INPUT_UNAVAILABLE_OR_INVALID'})
            continue
        output.append({'id': sample['id'], 'status': 'OK', **result})
        for key in totals:
            totals[key] += result[key]
    succeeded = sum(sample['status'] == 'OK' for sample in output)
    failed = len(output) - succeeded
    partial_cer = totals['errors'] / totals['referenceCharacters'] if totals['referenceCharacters'] else None
    return {'samples': output, 'summary': {'total': len(output), 'succeeded': succeeded,
            'failed': failed, 'complete': failed == 0, **totals,
            'cer': partial_cer if failed == 0 else None, 'cerOfSuccessful': partial_cer}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True, help='UTF-8 JSON manifest; paths are relative to it')
    args = parser.parse_args()
    result = evaluate(args.manifest)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result['summary']['failed']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
