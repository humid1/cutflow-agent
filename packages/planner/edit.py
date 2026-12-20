"""Validate a proposed contiguous edit against an immutable transcript snapshot."""
from __future__ import annotations

from planner import Sentence, normalize, validate_sentences


class EditError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def keyword_matches(sentences: list[Sentence], keyword: str) -> bool:
    keyword = normalize(keyword)
    return not keyword or any(keyword in normalize(sentence.text) for sentence in sentences)


def build_edit(sentences: list[Sentence], cues: list[dict], duration_ms: int,
               first_id: str, last_id: str, keyword: str, overrides: list[dict],
               layout: str) -> dict:
    validate_sentences(sentences)
    if duration_ms <= 0 or any(s.end_ms > duration_ms for s in sentences):
        raise EditError('INVALID_TRANSCRIPT', '转写超出素材时长。')
    positions = {s.id: i for i, s in enumerate(sentences)}
    if first_id not in positions or last_id not in positions or positions[first_id] > positions[last_id]:
        raise EditError('INVALID_RANGE', '请选择顺序正确的首尾句。')
    selected = sentences[positions[first_id]:positions[last_id] + 1]
    start, end = selected[0].start_ms, selected[-1].end_ms
    if not 20000 <= end - start <= 75000:
        raise EditError('INVALID_DURATION', '片段时长需在 20 至 75 秒之间。')
    if layout not in ('contain', 'cover'):
        raise EditError('INVALID_LAYOUT', '不支持的画面布局。')
    if not keyword_matches(selected, keyword):
        raise EditError('KEYWORD_MISSING', '所选原文不包含必含词。')
    cue_map = {}
    previous_end = 0
    for cue in cues:
        try:
            cue_id, left, right, text = cue['id'], cue['startMs'], cue['endMs'], cue['text']
            valid = (isinstance(cue_id, str) and cue_id and cue_id not in cue_map
                     and type(left) is int and type(right) is int and previous_end <= left < right <= duration_ms
                     and isinstance(text, str))
        except (KeyError, TypeError):
            valid = False
        if not valid:
            raise EditError('INVALID_CUE', '字幕时间或标识无效。')
        cue_map[cue_id] = cue
        previous_end = right
    replacement = {}
    for override in overrides:
        try:
            cue_id, text = override['cueId'], override['text']
            valid = (cue_id in cue_map and cue_id not in replacement and isinstance(text, str)
                     and bool(text.strip()) and len(text) <= 100 and not any(c in text for c in '\x00\r\n'))
        except (KeyError, TypeError):
            valid = False
        if not valid:
            raise EditError('INVALID_OVERRIDE', '字幕修改无效。')
        cue = cue_map[cue_id]
        if cue['endMs'] <= start or cue['startMs'] >= end:
            raise EditError('OVERRIDE_OUTSIDE_RANGE', '字幕修改已不在所选范围内。')
        replacement[cue_id] = text
    projected = [{'id': cue['id'], 'startMs': max(start, cue['startMs']) - start,
                  'endMs': min(end, cue['endMs']) - start,
                  'text': replacement.get(cue['id'], cue['text'])}
                 for cue in cues if cue['endMs'] > start and cue['startMs'] < end]
    if any(len(cue['text']) > 100 or any(c in cue['text'] for c in '\x00\r\n') for cue in projected):
        raise EditError('INVALID_CAPTION', '所选字幕不能包含空字符或换行，也不能超过 100 个字符，请修改字幕或按实际语音时间拆分转写。')
    if any(cue['endMs'] - cue['startMs'] < 10 for cue in projected):
        raise EditError('INVALID_CAPTION', '所选字幕裁切后不足 10 毫秒，请调整片段边界或字幕时间。')
    return {'source': {'firstSentenceId': first_id, 'lastSentenceId': last_id, 'inMs': start, 'outMs': end},
            'captionOverrides': [{'cueId': key, 'text': value} for key, value in replacement.items()],
            'layout': layout, 'captions': projected}
