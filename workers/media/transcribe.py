"""Convert speech recognition segments into source-timed transcript records."""
from __future__ import annotations

import argparse
import json
import math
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


def transcribe(path: Path, duration_ms: int, model_dir: Path, device: str = 'cpu', check_cancel=None,
               result_path: Path | None = None) -> dict:
    """Transcribe audio already normalized to the source clock using local weights."""
    if not model_dir.is_dir():
        raise ValueError('A local faster-whisper model directory is required')
    if result_path is not None and (check_cancel is None or result_path.name != 'transcript.json'
                                    or result_path.resolve().parent != path.resolve().parent
                                    or result_path.resolve() == path.resolve() or result_path.exists()):
        raise ValueError('Invalid transcript output path')
    if check_cancel is not None:
        # Isolate model initialization and inference so a cancelled worker can stop them.
        with (nullcontext(None) if result_path else tempfile.TemporaryDirectory(prefix='cutflow-transcript-', dir=path.resolve().parent)) as temp:
            output = result_path if result_path else Path(temp) / 'transcript.json'
            try:
                try:
                    run_cancellable([sys.executable, str(Path(__file__).resolve()), str(path.resolve()),
                                     str(model_dir.resolve()), str(duration_ms), str(output), '--device', device],
                                    check_cancel=check_cancel, capture_output=True)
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
    segments, info = model.transcribe(str(path.resolve()), language='zh', vad_filter=True)
    result = transcript_from_segments(segments, duration_ms, check_cancel)
    result['language'] = info.language
    result['model'] = model_dir.name
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('model', type=Path, help='Local model directory')
    parser.add_argument('duration_ms', type=int)
    parser.add_argument('output', type=Path)
    parser.add_argument('--device', choices=['cpu', 'cuda'], default='cpu')
    args = parser.parse_args()
    try:
        result = transcribe(args.source, args.duration_ms, args.model, args.device)
    except NoSpeechDetected:
        raise SystemExit(42) from None
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
