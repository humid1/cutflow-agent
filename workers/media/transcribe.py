"""Convert speech recognition segments into source-timed transcript records."""
from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from typing import Iterable, Protocol

if __package__:
    from .cancellable_process import run_cancellable
else:
    from cancellable_process import run_cancellable


class Segment(Protocol):
    start: float
    end: float
    text: str


class NoSpeechDetected(ValueError):
    """The recognizer returned no usable speech segments."""


MAX_HOTWORD_CHARS = 160


def normalize_hotwords(value: str | None) -> str:
    """Sanitize an optional hotword hint; empty result disables hotword decoding."""
    if not isinstance(value, str):
        return ''
    cleaned = ''.join(ch if ch.isalnum() or ch.isspace() or ch in '，,。' else ' ' for ch in value)
    words = [part for part in re.split(r'[\s，,。]+', cleaned) if part]
    return ' '.join(words)[:MAX_HOTWORD_CHARS].strip()


def pathological_repetition(result: dict) -> bool:
    """Detect runaway n-gram loops sometimes triggered by hotword decoding."""
    text = ''.join(ch for sentence in result.get('sentences', [])
                   for ch in sentence.get('text', '') if ch.isalnum())
    return bool(re.search(r'(.{1,12})\1{7,}', text))


def transcript_from_segments(segments: Iterable[Segment], duration_ms: int, check_cancel=None) -> dict:
    """Preserve segment times in the media clock and reject unusable output."""
    if duration_ms <= 0:
        raise ValueError('Media duration must be positive')
    sentences = []
    previous_end = 0
    iterator = iter(segments)
    while True:
        if check_cancel is not None:
            check_cancel()
        try:
            segment = next(iterator)
        except StopIteration:
            break
        if not isinstance(segment.text, str):
            raise ValueError('Transcript text must be a string')
        text = segment.text.strip()
        if not text:
            continue
        if not math.isfinite(segment.start) or not math.isfinite(segment.end):
            raise ValueError('Transcript timestamps must be finite')
        start, end = round(segment.start * 1000), round(segment.end * 1000)
        # Decoders may round the last timestamp slightly beyond the container duration.
        if duration_ms < end <= duration_ms + 500:
            end = duration_ms
        if start < previous_end or end <= start or end > duration_ms:
            raise ValueError('Transcript timestamps must be ordered and within the source')
        sentences.append({'id': f's{len(sentences) + 1}', 'startMs': start, 'endMs': end, 'text': text})
        previous_end = end
    if not sentences:
        raise NoSpeechDetected('No speech detected')
    return {'sentences': sentences}


def _run_once(path: Path, duration_ms: int, model_dir: Path, device: str = 'cpu',
              check_cancel=None, result_path: Path | None = None, hotwords: str | None = None) -> dict:
    """Transcribe audio already normalized to the source clock using local weights."""
    if not model_dir.is_dir():
        raise ValueError('A local faster-whisper model directory is required')
    if result_path is not None and (check_cancel is None or result_path.name != 'transcript.json'
                                    or result_path.resolve().parent != path.resolve().parent
                                    or result_path.resolve() == path.resolve() or result_path.exists()):
        raise ValueError('Invalid transcript output path')
    hotwords = normalize_hotwords(hotwords)
    if check_cancel is not None:
        # Isolate model initialization and inference so a cancelled worker can stop them.
        with (nullcontext(None) if result_path else tempfile.TemporaryDirectory(prefix='cutflow-transcript-', dir=path.resolve().parent)) as temp:
            output = result_path if result_path else Path(temp) / 'transcript.json'
            try:
                command = [sys.executable, str(Path(__file__).resolve()), str(path.resolve()),
                           str(model_dir.resolve()), str(duration_ms), str(output), '--device', device]
                if hotwords:
                    command += ['--hotwords', hotwords]
                try:
                    run_cancellable(command, check_cancel=check_cancel, capture_output=True)
                except subprocess.CalledProcessError as exc:
                    if exc.returncode == 42:
                        raise NoSpeechDetected('No speech detected') from exc
                    raise
                check_cancel()
                return json.loads(output.read_text(encoding='utf-8'))
            finally:
                if result_path is not None:
                    output.unlink(missing_ok=True)
    from faster_whisper import WhisperModel

    model = WhisperModel(str(model_dir.resolve()), device=device,
                         compute_type='int8' if device == 'cpu' else 'float16', local_files_only=True)
    kwargs = {'hotwords': hotwords} if hotwords else {}
    segments, info = model.transcribe(str(path.resolve()), language='zh', vad_filter=True, **kwargs)
    result = transcript_from_segments(segments, duration_ms, check_cancel)
    result['language'] = info.language
    result['model'] = model_dir.name
    return result


def transcribe(path: Path, duration_ms: int, model_dir: Path, device: str = 'cpu', check_cancel=None,
               result_path: Path | None = None, hotwords: str | None = None) -> dict:
    """Run transcription with optional hotwords, falling back to plain decoding on failure."""
    hotwords = normalize_hotwords(hotwords)
    if hotwords:
        try:
            candidate = _run_once(path, duration_ms, model_dir, device, check_cancel, result_path, hotwords)
            if not pathological_repetition(candidate):
                candidate['hotwordsApplied'] = True
                return candidate
        except NoSpeechDetected:
            raise
        except Exception:
            # Exception fallback covers older engines or prompts that fail on this input.
            if check_cancel is not None:
                check_cancel()
        if result_path is not None:
            result_path.unlink(missing_ok=True)
        fallback = _run_once(path, duration_ms, model_dir, device, check_cancel, result_path, None)
        fallback['hotwordsFallback'] = True
        return fallback
    return _run_once(path, duration_ms, model_dir, device, check_cancel, result_path, None)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('model', type=Path, help='Local model directory')
    parser.add_argument('duration_ms', type=int)
    parser.add_argument('output', type=Path)
    parser.add_argument('--device', choices=['cpu', 'cuda'], default='cpu')
    parser.add_argument('--hotwords', default=None)
    args = parser.parse_args()
    try:
        result = _run_once(args.source, args.duration_ms, args.model, args.device, hotwords=args.hotwords)
    except NoSpeechDetected:
        raise SystemExit(42) from None
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
