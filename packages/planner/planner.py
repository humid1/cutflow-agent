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


def topic_clues(value: str) -> list[str]:
    """Extract bounded literal clues; these are not semantic synonyms or evidence by themselves."""
    text = unicodedata.normalize('NFKC', value).casefold()
    clues = []
    seen = set()
    for match in re.finditer(r'[\u4e00-\u9fff]+|[a-z0-9]+', text):
        part = match.group()
        parts = [part[i:i + 2] for i in range(len(part) - 1)] if '\u4e00' <= part[0] <= '\u9fff' else [part]
        for clue in parts:
            if len(clue) >= 2 and clue not in seen:
                seen.add(clue)
                clues.append(clue)
                if len(clues) == 64:
                    return clues
    return clues


def clue_mask(text: str, clues: list[str]) -> int:
    mask = 0
    for index, clue in enumerate(clues):
        if clue in text:
            mask |= 1 << index
    return mask


def enough_clues(mask: int, clues: list[str]) -> bool:
    return bool(clues) and mask.bit_count() * 3 >= len(clues) * 2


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


def _window_overlap(start: int, end: int, other_start: int, other_end: int) -> float:
    intersection = max(0, min(end, other_end) - max(start, other_start))
    union = max(end, other_end) - min(start, other_start)
    return intersection / union


def select(sentences: list[Sentence], topic: str, target_sec: int = 45,
           required_keyword: str = '', reorder=None, ranking_info: dict | None = None) -> list[dict]:
    """Return up to three source-grounded windows, with half-open millisecond times."""
    validate_sentences(sentences)
    clues = topic_clues(topic)
    topic = normalize(topic)
    keyword = normalize(required_keyword)
    if not topic or target_sec not in (30, 45, 60):
        raise ValueError('A topic and supported target duration are required')
    # Evidence must occur within a sentence; cache normalization and matches once.
    normalized = [normalize(s.text) for s in sentences]
    topic_matches = [topic in text for text in normalized]
    topic_masks = [clue_mask(text, clues) for text in normalized]
    keyword_matches = [bool(keyword) and keyword in text for text in normalized]
    # Unicode composition can cross a sentence boundary. Retain the original full-window
    # check for such unusual transcripts, so evidence and normalization stay consistent.
    boundary_sensitive = any(normalize(sentences[i - 1].text + sentences[i].text) != normalized[i - 1] + normalized[i]
                             for i in range(1, len(sentences)))
    candidates = []
    for left in range(len(sentences)):
        topic_count = keyword_count = mask = 0
        for right in range(left, len(sentences)):
            topic_count += topic_matches[right]
            mask |= topic_masks[right]
            keyword_count += keyword_matches[right]
            start, end = sentences[left].start_ms, sentences[right].end_ms
            seconds = (end - start) / 1000
            if seconds > 75:
                break
            if seconds < 20:
                continue
            if (not topic_count and not enough_clues(mask, clues)) or (keyword and not keyword_count):
                continue
            verified_mask = mask
            if boundary_sensitive:
                text = normalize(''.join(s.text for s in sentences[left:right + 1]))
                if (topic_count and topic not in text) or (keyword and keyword not in text):
                    continue
                if not topic_count:
                    verified_mask &= clue_mask(text, clues)
                    if not enough_clues(verified_mask, clues):
                        continue
            duration_score = max(0, 1 - abs(seconds - target_sec) / 30)
            complete = float(bool(re.search(r'[。！？.!?]$', sentences[right].text.strip())))
            before = start - sentences[left - 1].end_ms if left else 1000
            after = sentences[right + 1].start_ms - end if right + 1 < len(sentences) else 1000
            pause = min(1, max(0, before) / 500, max(0, after) / 500)
            coverage = 1 if topic_count else verified_mask.bit_count() / len(clues)
            score = 0.4 * coverage + 0.3 * complete + 0.2 * duration_score + 0.1 * pause
            candidates.append((round(score, 6), abs(seconds - target_sec), start, end, left, right, bool(topic_count), verified_mask))
    candidates.sort(key=lambda c: (-c[0], c[1], c[2]))
    if ranking_info is not None:
        ranking_info['mode'] = 'rules'
    if reorder is not None and len(candidates) > 1:
        # Give the model distinct valid windows rather than near-duplicates of the
        # highest scoring passage. The rule ordering remains the fallback.
        pool = []
        for candidate in candidates:
            if all(_window_overlap(candidate[2], candidate[3], item[2], item[3]) <= .60
                   for item in pool):
                pool.append(candidate)
                if len(pool) == 8:
                    break
        windows = []
        size = 0
        for index, (_, _, start, end, left, right, _, _) in enumerate(pool if len(pool) > 1 else []):
            context = sentences[max(0, left - 1):min(len(sentences), right + 2)]
            size += sum(len(sentence.text) + len(sentence.id) for sentence in context)
            if len(context) > 80 or size > 16000:
                windows = []
                break
            windows.append({'id': f'w{index}', 'durationMs': end - start,
                            'sentences': [{'id': sentence.id, 'text': sentence.text} for sentence in sentences[left:right + 1]],
                            'before': {'id': sentences[left - 1].id, 'text': sentences[left - 1].text} if left else None,
                            'after': {'id': sentences[right + 1].id, 'text': sentences[right + 1].text} if right + 1 < len(sentences) else None})
        ids = [window['id'] for window in windows]
        order = reorder({'topic': topic, 'targetSec': target_sec, 'requiredKeyword': keyword, 'windows': windows}) if windows else None
        if (isinstance(order, list) and len(order) == len(ids) and all(isinstance(item, str) for item in order)
                and len(set(order)) == len(ids) and set(order) == set(ids)):
            by_id = dict(zip(ids, pool))
            chosen = set(pool)
            candidates = [by_id[item] for item in order] + [candidate for candidate in candidates if candidate not in chosen]
            if ranking_info is not None:
                ranking_info['mode'] = 'model'
        elif ranking_info is not None and len(pool) > 1:
            ranking_info['mode'] = 'rules_fallback'
    selected = []
    for score, duration_delta, start, end, left, right, exact_topic, mask in candidates:
        if all(_window_overlap(start, end, existing['inMs'], existing['outMs']) <= 0.60 for existing in selected):
            topic_ids = ([sentences[i].id for i in range(left, right + 1) if topic_matches[i]] if exact_topic
                         else [sentences[i].id for i in range(left, right + 1) if topic_masks[i] & mask])
            keyword_ids = [sentences[i].id for i in range(left, right + 1) if keyword_matches[i]]
            warnings = []
            if not exact_topic:
                warnings.append('仅匹配部分主题线索，请回听核对是否符合主题')
            if duration_delta > 5:
                warnings.append('时长与目标相差超过 5 秒')
            if re.match(r'^(这|那|它|他|她|所以|因此)', sentences[left].text.strip()):
                warnings.append('开头可能依赖上文，请回听')
            if left and re.search(r'如果|但是|不过|前提|只有|除非', sentences[left - 1].text):
                warnings.append('前一句可能包含限定条件，请回听')
            evidence_ids = set(topic_ids) | set(keyword_ids)
            candidate = {'firstSentenceId': sentences[left].id, 'lastSentenceId': sentences[right].id,
                         'inMs': start, 'outMs': end,
                         'evidenceSentenceIds': [sentences[i].id for i in range(left, right + 1)
                                                 if sentences[i].id in evidence_ids],
                         'topicEvidenceSentenceIds': topic_ids,
                         'keywordEvidenceSentenceIds': keyword_ids,
                         'topicMatch': 'exact' if exact_topic else 'clues',
                         'reason': '原文包含主题' + ('和必含词' if keyword else ''), 'warnings': warnings, 'score': score}
            if not exact_topic:
                matched = [clue for index, clue in enumerate(clues) if mask & (1 << index)]
                candidate['matchedTopicClues'] = matched
                candidate['reason'] = '原文命中主题线索：' + '、'.join(matched[:6]) + ('等' if len(matched) > 6 else '')
                if keyword:
                    candidate['reason'] += '；包含必含原话'
            selected.append(candidate)
        if len(selected) == 3:
            break
    return selected


def _one_edit_apart(a: str, b: str) -> bool:
    """Check exactly one insertion, deletion or substitution without fuzzy dependencies."""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    if len(a) > len(b):
        a, b = b, a
    i = j = differences = 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
        else:
            differences += 1
            if differences > 1:
                return False
            j += 1
    return True


def diagnose_empty(sentences: list[Sentence], topic: str, required_keyword: str = '') -> dict:
    """Explain an empty result; similar sentences are pointers, never matching evidence."""
    validate_sentences(sentences)
    clues = topic_clues(topic)
    topic, keyword = normalize(topic), normalize(required_keyword)
    texts = [normalize(sentence.text) for sentence in sentences]
    if keyword and not any(keyword in text for text in texts):
        suggestions = []
        budget = 50000
        truncated = False
        # Limit work and false positives; one-character or punctuation-heavy phrases
        # are intentionally not approximated. Scan in source order, at most three cues.
        if 2 <= len(keyword) <= 24 and keyword.isalnum():
            sizes = (len(keyword),) if len(keyword) == 2 else (len(keyword), len(keyword) - 1, len(keyword) + 1)
            for index, (sentence, text) in enumerate(zip(sentences, texts)):
                count = min(len(text), budget)
                for start in range(count):
                    if any(len(part := text[start:start + size]) == size and part.isalnum() and _one_edit_apart(keyword, part)
                           for size in sizes):
                        suggestions.append({'sentenceId': sentence.id, 'startMs': sentence.start_ms,
                                            'endMs': sentence.end_ms, 'text': sentence.text})
                        break
                budget -= count
                if len(suggestions) == 3:
                    break
                if budget <= 0:
                    truncated = count < len(text) or index + 1 < len(sentences)
                    break
        return {'code': 'KEYWORD_NOT_FOUND', 'suggestions': suggestions, 'scanTruncated': truncated}
    if topic and not any(topic in text for text in texts):
        mask = 0
        for text in texts:
            mask |= clue_mask(text, clues)
        if not enough_clues(mask, clues):
            return {'code': 'TOPIC_NOT_FOUND', 'suggestions': [], 'scanTruncated': False}
    return {'code': 'NO_MATCHING_WINDOW', 'suggestions': [], 'scanTruncated': False}
