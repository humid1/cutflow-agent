"""Calculate character error rate without sending transcripts outside the machine."""
from __future__ import annotations

import argparse
import json
import unicodedata
from pathlib import Path

MAX_CELLS = 5_000_000
MAX_CHARACTERS = 20_000


def normalize(text: str) -> str:
    """Normalize width and case, and omit punctuation, symbols and whitespace.

    This does not convert between traditional and simplified Chinese.
    """
    return ''.join(ch for ch in unicodedata.normalize('NFKC', text).casefold() if ch.isalnum())


def calculate(reference: str, hypothesis: str) -> dict:
    reference, hypothesis = normalize(reference), normalize(hypothesis)
    if not reference:
        raise ValueError('Reference must contain at least one letter or number')
    if max(len(reference), len(hypothesis)) > MAX_CHARACTERS or len(reference) * len(hypothesis) > MAX_CELLS:
        raise ValueError('Input is too large; evaluate smaller aligned segments')
    # Entries are (distance, substitutions, deletions, insertions).
    previous = [(j, 0, 0, j) for j in range(len(hypothesis) + 1)]
    for i, expected in enumerate(reference, 1):
        current = [(i, 0, i, 0)]
        for j, observed in enumerate(hypothesis, 1):
            diagonal = previous[j - 1]
            if expected == observed:
                current.append(diagonal)
                continue
            deletion, insertion = previous[j], current[j - 1]
            candidates = [(diagonal[0] + 1, diagonal[1] + 1, diagonal[2], diagonal[3]),
                          (deletion[0] + 1, deletion[1], deletion[2] + 1, deletion[3]),
                          (insertion[0] + 1, insertion[1], insertion[2], insertion[3] + 1)]
            current.append(min(candidates, key=lambda candidate: candidate[0]))
        previous = current
    distance, substitutions, deletions, insertions = previous[-1]
    return {'referenceCharacters': len(reference), 'hypothesisCharacters': len(hypothesis),
            'substitutions': substitutions, 'deletions': deletions, 'insertions': insertions,
            'errors': distance, 'cer': distance / len(reference)}


def analysis_text(path: Path) -> str:
    value = json.loads(path.read_text(encoding='utf-8-sig'))
    transcript = value.get('transcript', value) if isinstance(value, dict) else None
    sentences = transcript.get('sentences') if isinstance(transcript, dict) else None
    if not isinstance(sentences, list) or not all(isinstance(item, dict) and isinstance(item.get('text'), str) for item in sentences):
        raise ValueError('Analysis JSON must contain transcript sentences with text')
    return ''.join(item['text'] for item in sentences)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--reference', type=Path, required=True, help='UTF-8 reference transcript')
    parser.add_argument('--hypothesis', type=Path, required=True, help='UTF-8 transcript or analysis JSON')
    parser.add_argument('--hypothesis-json', action='store_true', help='Read transcript.sentences from analysis JSON')
    args = parser.parse_args()
    reference = args.reference.read_text(encoding='utf-8-sig')
    hypothesis = analysis_text(args.hypothesis) if args.hypothesis_json else args.hypothesis.read_text(encoding='utf-8-sig')
    print(json.dumps(calculate(reference, hypothesis), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
