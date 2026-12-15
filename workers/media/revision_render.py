"""Render a previously validated local revision against its matching source."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from render import render


def render_spec(revision: dict) -> dict:
    """Map projected caption times back to the source clock expected by render()."""
    try:
        edit = revision['edit']
        start, end = edit['source']['inMs'], edit['source']['outMs']
        layout, captions = edit['layout'], edit['captions']
        if type(start) is not int or type(end) is not int or start < 0 or end <= start:
            raise ValueError('Invalid source interval')
        if layout not in ('contain', 'cover') or not isinstance(captions, list):
            raise ValueError('Invalid layout or captions')
        cues = []
        previous = 0
        for caption in captions:
            left, right, text = caption['startMs'], caption['endMs'], caption['text']
            if (type(left) is not int or type(right) is not int or not previous <= left < right <= end - start
                    or not isinstance(text, str) or len(text) > 100 or '\r' in text or '\n' in text):
                raise ValueError('Invalid projected caption')
            cues.append({'startMs': start + left, 'endMs': start + right, 'text': text})
            previous = right
        return {'inMs': start, 'outMs': end, 'layout': layout, 'cues': cues}
    except (KeyError, TypeError) as exc:
        raise ValueError('Invalid revision document') from exc


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('revision', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--quality', choices=['preview', 'export'], default='preview')
    args = parser.parse_args()
    if args.output.resolve() == args.revision.resolve():
        parser.error('Output must differ from revision file')
    document = json.loads(args.revision.read_text(encoding='utf-8'))
    render(args.source, args.output, render_spec(document), args.quality)


if __name__ == '__main__':
    main()
