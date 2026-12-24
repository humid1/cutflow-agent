"""Render a previously validated local revision against its matching source."""
from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from pathlib import Path

if __package__:
    from .render import render, project_cues, srt_document, STYLES
    from .quality import check_output
else:
    from render import render, project_cues, srt_document, STYLES
    from quality import check_output


def render_spec(revision: dict) -> dict:
    """Map projected caption times back to the source clock expected by render().

    Legacy documents without style/highlightWords render identically under defaults.
    """
    try:
        edit = revision['edit']
        start, end = edit['source']['inMs'], edit['source']['outMs']
        layout, captions = edit['layout'], edit['captions']
        if type(start) is not int or type(end) is not int or start < 0 or end <= start:
            raise ValueError('Invalid source interval')
        if layout not in ('contain', 'cover') or not isinstance(captions, list):
            raise ValueError('Invalid layout or captions')
        style = edit.get('style', 'standard')
        if style not in STYLES:
            raise ValueError('Invalid caption style')
        cues = []
        previous = 0
        for caption in captions:
            left, right, text = caption['startMs'], caption['endMs'], caption['text']
            if (type(left) is not int or type(right) is not int or not previous <= left < right <= end - start or right - left < 10
                    or not isinstance(text, str) or len(text) > 100 or any(c in text for c in '\x00\r\n')):
                raise ValueError('Invalid projected caption')
            item = {'startMs': start + left, 'endMs': start + right, 'text': text}
            spans = caption.get('highlights')
            if spans is not None:
                if (not isinstance(spans, list)
                        or any(not isinstance(s, (list, tuple)) or len(s) != 2
                               or not all(type(v) is int for v in s) or not 0 <= s[0] < s[1] <= len(text)
                               for s in spans)):
                    raise ValueError('Invalid caption highlights')
                if spans:
                    item['highlights'] = [list(s) for s in spans]
            cues.append(item)
            previous = right
        return {'inMs': start, 'outMs': end, 'layout': layout, 'style': style, 'cues': cues}
    except (KeyError, TypeError) as exc:
        raise ValueError('Invalid revision document') from exc


def revision_srt(revision: dict) -> str:
    """Build external SRT from the exact cues used by hard-subtitle rendering."""
    spec = render_spec(revision)
    plain = [{'startMs': c['startMs'], 'endMs': c['endMs'], 'text': c['text']} for c in spec['cues']]
    cues = project_cues(plain, spec['inMs'], spec['outMs'])
    return srt_document(cues)


def render_verified(source: Path, output: Path, revision: dict, quality: str, on_stage=None,
                    attempt_id: str | None = None, check_cancel=None) -> None:
    if source.resolve() == output.resolve() or (source.exists() and output.exists() and os.path.samefile(source, output)):
        raise ValueError('Output must differ from source')
    spec = render_spec(revision)
    if attempt_id is not None and not re.fullmatch(r'[0-9a-f]{32}-[0-9a-f]{32}', attempt_id):
        raise ValueError('Invalid attempt identifier')
    prefix = f'.cutflow-render-{attempt_id}-' if attempt_id is not None else '.cutflow-render-'
    # Place temporary output beside the final file so replacement is atomic on the same volume.
    with tempfile.TemporaryDirectory(prefix=prefix, dir=output.resolve().parent) as temp:
        candidate = Path(temp) / 'candidate.mp4'
        if on_stage is not None:
            on_stage('render')
        if attempt_id is not None:
            render(source, candidate, spec, quality, check_cancel=check_cancel, work_dir=candidate.parent)
        elif check_cancel:
            render(source, candidate, spec, quality, check_cancel=check_cancel)
        else:
            render(source, candidate, spec, quality)
        if on_stage is not None:
            on_stage('verify')
        if check_cancel:
            check_output(candidate, spec['outMs'] - spec['inMs'], quality, check_cancel=check_cancel)
            check_cancel()
        else:
            check_output(candidate, spec['outMs'] - spec['inMs'], quality)
        os.replace(candidate, output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('revision', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--quality', choices=['preview', 'export'], default='preview')
    args = parser.parse_args()
    if args.output.resolve() == args.revision.resolve() or (args.output.exists() and args.revision.exists() and os.path.samefile(args.output, args.revision)):
        parser.error('Output must differ from revision file')
    document = json.loads(args.revision.read_text(encoding='utf-8'))
    render_verified(args.source, args.output, document, args.quality)


if __name__ == '__main__':
    main()
