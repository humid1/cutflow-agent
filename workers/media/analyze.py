"""Local media analysis pipeline. A caller owns persistence and task scheduling."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'packages' / 'planner'))
from planner import Sentence, select, diagnose_empty
if __package__:
    from .probe import probe
    from .extract_audio import extract_audio
    from .transcribe import transcribe
else:
    from probe import probe
    from extract_audio import extract_audio
    from transcribe import transcribe


class AnalysisError(Exception):
    def __init__(self, stage: str, cause: Exception):
        super().__init__(f'{stage}: {cause}')
        self.stage = stage
        self.cause = cause


def analyze(source: Path, model: Path, topic: str, target_sec: int = 45,
            required_keyword: str = '', device: str = 'cpu', check_cancel=None, on_stage=None) -> dict:
    """Run analysis synchronously and remove intermediate audio on normal exit or cancellation."""
    def check():
        if check_cancel is not None:
            check_cancel()
    def enter(stage):
        check()
        if on_stage is not None:
            on_stage(stage)
    enter('probe')
    try:
        metadata = probe(source, check_cancel=check) if check_cancel is not None else probe(source)
    except Exception as exc:
        raise AnalysisError('probe', exc) from exc
    enter('extract_audio')
    with tempfile.TemporaryDirectory(prefix='cutflow-analysis-') as work:
        audio = Path(work) / 'speech.wav'
        try:
            if check_cancel is not None:
                extract_audio(source, audio, check_cancel=check)
            else:
                extract_audio(source, audio)
        except Exception as exc:
            raise AnalysisError('extract_audio', exc) from exc
        enter('transcribe')
        try:
            if check_cancel is None:
                transcript = transcribe(audio, metadata['durationMs'], model, device)
            else:
                transcript = transcribe(audio, metadata['durationMs'], model, device, check_cancel=check)
        except Exception as exc:
            raise AnalysisError('transcribe', exc) from exc
    enter('select')
    try:
        sentences = [Sentence(s['id'], s['startMs'], s['endMs'], s['text'])
                     for s in transcript['sentences']]
        candidates = select(sentences, topic, target_sec, required_keyword)
        diagnostics = None if candidates else diagnose_empty(sentences, topic, required_keyword)
    except Exception as exc:
        raise AnalysisError('select', exc) from exc
    return {'media': metadata, 'transcript': transcript, 'candidates': candidates, 'diagnostics': diagnostics}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('model', type=Path)
    parser.add_argument('topic')
    parser.add_argument('output', type=Path)
    parser.add_argument('--target-sec', choices=[30, 45, 60], type=int, default=45)
    parser.add_argument('--keyword', default='')
    parser.add_argument('--device', choices=['cpu', 'cuda'], default='cpu')
    args = parser.parse_args()
    if args.output.resolve() == args.source.resolve() or args.output.resolve().is_relative_to(args.model.resolve()):
        parser.error('Output must be separate from source and model')
    result = analyze(args.source, args.model, args.topic, args.target_sec, args.keyword, args.device)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
