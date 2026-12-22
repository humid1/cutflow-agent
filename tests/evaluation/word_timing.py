"""Summarize local recognizer word timings without printing source or transcript text."""
from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path


def summarize(segments) -> dict:
    totals = {'segments': 0, 'segments_with_words': 0, 'segments_without_words': 0,
              'segments_with_multiple_sentence_marks': 0,
              'words': 0, 'nonfinite_word_times': 0, 'nonpositive_word_durations': 0,
              'zero_word_durations': 0, 'negative_word_durations': 0,
              'overlapping_words': 0, 'words_outside_segment': 0, 'word_text_mismatched_segments': 0,
              'segments_with_invalid_word_times': 0, 'segments_with_unreliable_words': 0}
    for segment in segments:
        totals['segments'] += 1
        totals['segments_with_multiple_sentence_marks'] += sum(ch in '。！？!?；;' for ch in segment.text) > 1
        words = segment.words or []
        if not words:
            totals['segments_without_words'] += 1
            continue
        totals['segments_with_words'] += 1
        totals['words'] += len(words)
        mismatch = ''.join(word.word for word in words).strip() != segment.text.strip()
        totals['word_text_mismatched_segments'] += mismatch
        invalid_timing = False
        previous_end = None
        for word in words:
            start, end = float(word.start), float(word.end)
            if not math.isfinite(start) or not math.isfinite(end):
                totals['nonfinite_word_times'] += 1
                invalid_timing = True
                continue
            nonpositive = end <= start
            outside = start < segment.start or end > segment.end
            overlap = previous_end is not None and start < previous_end
            totals['nonpositive_word_durations'] += nonpositive
            totals['zero_word_durations'] += end == start
            totals['negative_word_durations'] += end < start
            totals['words_outside_segment'] += outside
            totals['overlapping_words'] += overlap
            invalid_timing |= nonpositive or outside or overlap
            previous_end = end if previous_end is None else max(previous_end, end)
        totals['segments_with_invalid_word_times'] += invalid_timing
        totals['segments_with_unreliable_words'] += invalid_timing or mismatch
    return {key: int(value) for key, value in totals.items()}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--media', type=Path, required=True, help='Local audio or video; no text is printed')
    parser.add_argument('--model', type=Path, required=True, help='Existing local faster-whisper model directory')
    parser.add_argument('--compare', action='store_true', help='Also run once without word timestamps')
    args = parser.parse_args()
    if not args.media.is_file() or not args.model.is_dir():
        parser.error('A local media file and model directory are required')
    from faster_whisper import WhisperModel

    model = WhisperModel(str(args.model.resolve()), device='cpu', compute_type='int8', local_files_only=True)
    for word_timestamps in ((False, True) if args.compare else (True,)):
        start = time.monotonic()
        segments, info = model.transcribe(str(args.media.resolve()), language='zh', vad_filter=True,
                                          word_timestamps=word_timestamps)
        summary = summarize(segments)
        summary.update(word_timestamps=word_timestamps, seconds=round(time.monotonic() - start, 2),
                       language=info.language)
        print(json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
