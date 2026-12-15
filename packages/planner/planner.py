"""Deterministic transcript-based candidate selection for the first prototype."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class Sentence:
    id: str
    start_ms: int
    end_ms: int
    text: str


def normalize(value: str) -> str:
    return ''.join(unicodedata.normalize('NFKC', value).casefold().split())


def validate_sentences(sentences: list[Sentence]) -> None:
    seen = set()
    previous_end = 0
    for s in sentences:
        if (not s.id or s.id in seen or not isinstance(s.start_ms, int)
                or not isinstance(s.end_ms, int) or s.start_ms < previous_end
                or s.end_ms <= s.start_ms or not s.text.strip()):
            raise ValueError('Sentences must have unique IDs and ordered, non-overlapping times')
        seen.add(s.id)
        previous_end = s.end_ms


def select(sentences: list[Sentence], topic: str, target_sec: int = 45,
           required_keyword: str = '') -> list[dict]:
    """Return up to three source-grounded windows, with half-open millisecond times."""
    validate_sentences(sentences)
    topic = normalize(topic)
    keyword = normalize(required_keyword)
    if not topic or target_sec not in (30, 45, 60):
        raise ValueError('A topic and supported target duration are required')
    # Without a Chinese tokenizer, require literal topic evidence rather than guessing synonyms.
    candidates = []
    for left in range(len(sentences)):
        for right in range(left, len(sentences)):
            start, end = sentences[left].start_ms, sentences[right].end_ms
            seconds = (end - start) / 1000
            if seconds > 75:
                break
            if seconds < 20:
                continue
            window = sentences[left:right + 1]
            text = normalize(''.join(s.text for s in window))
            if topic not in text or (keyword and keyword not in text):
                continue
            topic_ids = [s.id for s in window if topic in normalize(s.text)]
            keyword_ids = [s.id for s in window if keyword and keyword in normalize(s.text)]
            # Phrase matches crossing sentence boundaries have no single evidence sentence.
            if not topic_ids or (keyword and not keyword_ids):
                continue
            duration_score = max(0, 1 - abs(seconds - target_sec) / 30)
            complete = float(bool(re.search(r'[。！？.!?]$', window[-1].text.strip())))
            before = start - sentences[left - 1].end_ms if left else 1000
            after = sentences[right + 1].start_ms - end if right + 1 < len(sentences) else 1000
            pause = min(1, max(0, before) / 500, max(0, after) / 500)
            score = 0.4 + 0.3 * complete + 0.2 * duration_score + 0.1 * pause
            warnings = []
            if abs(seconds - target_sec) > 5:
                warnings.append('时长与目标相差超过 5 秒')
            if re.match(r'^(这|那|它|他|她|所以|因此)', window[0].text.strip()):
                warnings.append('开头可能依赖上文，请回听')
            if left and re.search(r'如果|但是|不过|前提|只有|除非', sentences[left - 1].text):
                warnings.append('前一句可能包含限定条件，请回听')
            candidates.append({'firstSentenceId': window[0].id, 'lastSentenceId': window[-1].id,
                               'inMs': start, 'outMs': end, 'evidenceSentenceIds': list(dict.fromkeys(topic_ids + keyword_ids)),
                               'reason': '原文包含主题' + ('和必含词' if keyword else ''),
                               'warnings': warnings, 'score': round(score, 6)})
    candidates.sort(key=lambda c: (-c['score'], abs((c['outMs'] - c['inMs']) / 1000 - target_sec), c['inMs']))
    selected = []
    for candidate in candidates:
        def overlap(other: dict) -> float:
            intersection = max(0, min(candidate['outMs'], other['outMs']) - max(candidate['inMs'], other['inMs']))
            union = max(candidate['outMs'], other['outMs']) - min(candidate['inMs'], other['inMs'])
            return intersection / union
        if all(overlap(existing) <= 0.60 for existing in selected):
            selected.append(candidate)
        if len(selected) == 3:
            break
    return selected
