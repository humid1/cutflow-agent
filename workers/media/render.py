"""Render an immutable, single-interval edit using a shared subtitle timeline."""
from __future__ import annotations

import argparse
import html
import json
import os
import subprocess
import tempfile
import unicodedata
from contextlib import nullcontext
from pathlib import Path

if __package__:
    from .cancellable_process import run_cancellable
else:
    from cancellable_process import run_cancellable


STYLES = ('standard', 'bold', 'minimal')
# ASS colours are &HAABBGGRR. Primary white stays unchanged; highlight uses warm gold.
HIGHLIGHT_COLOR = '&H00D7FF'
DEFAULT_PRIMARY_COLOR = '&Hffffff'
STYLE_HEADERS = {
    'standard': None,  # Keeps the legacy portrait-v2 ASS header byte-for-byte.
    'bold': 'Style: Default,Arial,21,&Hffffff,&Hffffff,&H0,&H80000000,-1,0,0,0,100,100,0,0,1,2,1,2,12,12,42,1',
    'minimal': 'Style: Default,Arial,15,&Hffffff,&Hffffff,&H60000000,&H80000000,0,0,0,0,100,100,0,0,3,1,0,2,12,12,24,1',
}


def project_cues(cues: list[dict], start: int, end: int) -> list[dict]:
    result = []
    for cue in cues:
        left, right = max(start, cue['startMs']), min(end, cue['endMs'])
        if left < right:
            item = {'startMs': left - start, 'endMs': right - start, 'text': cue['text']}
            if cue.get('highlights'):
                # Highlight spans index characters of cue['text'], which is never sliced.
                item['highlights'] = cue['highlights']
            result.append(item)
    return result


def ass_timestamp(centiseconds: int) -> str:
    h, remainder = divmod(centiseconds, 360000)
    m, remainder = divmod(remainder, 6000)
    s, cs = divmod(remainder, 100)
    return f'{h}:{m:02}:{s:02}.{cs:02}'


def srt_timestamp(milliseconds: int) -> str:
    if type(milliseconds) is not int or milliseconds < 0:
        raise ValueError('Invalid subtitle timestamp')
    h, remainder = divmod(milliseconds, 3600000)
    m, remainder = divmod(remainder, 60000)
    s, ms = divmod(remainder, 1000)
    return f'{h:02}:{m:02}:{s:02},{ms:03}'


def srt_document(cues: list[dict]) -> str:
    """Format clip-relative cues as UTF-8 SRT without inline styling or HTML tags."""
    blocks = []
    for index, cue in enumerate(cues, start=1):
        start, end, text = cue['startMs'], cue['endMs'], cue['text']
        if type(start) is not int or type(end) is not int or start < 0 or end <= start:
            raise ValueError('Invalid subtitle interval')
        if not isinstance(text, str) or any(c in text for c in '\x00\r\n'):
            raise ValueError('Invalid subtitle text')
        escaped = html.escape(text, quote=False)
        blocks.append(f'{index}\n{srt_timestamp(start)} --> {srt_timestamp(end)}\n{escaped}\n')
    return '\n'.join(blocks)


def ass_text(text: str) -> str:
    """Escape literal text for libass, including braces and ASS backslash sequences."""
    return text.replace('\\', '\\\u2060').replace('{', r'\{').replace('}', r'\}')


def ass_wrapped_text(text: str, ranges: list | None = None) -> str:
    """Insert display-only line breaks without interpreting user-provided ASS markup.

    Widths are conservative approximations, not font metrics. Keep combining marks,
    variation selectors and common joined emoji with the preceding base character.
    Optional [start, end) character ranges mark literal keyword highlights.
    """
    clusters: list[str] = []
    cluster_pos: list[int] = []
    for index, char in enumerate(text):
        code = ord(char)
        attached = (unicodedata.category(char).startswith('M') or char == '\u200d'
                    or 0x1f3fb <= code <= 0x1f3ff or 0xe0020 <= code <= 0xe007f
                    or bool(clusters and clusters[-1].endswith('\u200d')))
        regional = 0x1f1e6 <= code <= 0x1f1ff
        if regional and clusters:
            previous = clusters[-1]
            attached = len(previous) == 1 and 0x1f1e6 <= ord(previous) <= 0x1f1ff
        if attached and clusters:
            clusters[-1] += char
        else:
            clusters.append(char)
            cluster_pos.append(index)
    highlighted = []
    for start_index in cluster_pos:
        marked = False
        for span in ranges or []:
            if (isinstance(span, (list, tuple)) and len(span) == 2
                    and all(type(v) is int for v in span)
                    and span[0] <= start_index < span[1]):
                marked = True
                break
        highlighted.append(marked)
    def width(cluster: str) -> int:
        return max(2 if unicodedata.east_asian_width(char) in ('W', 'F') or char in 'MWmw' else 1
                   for char in cluster)

    # Long captions need more lines: reduce font size rather than allowing the
    # line stack to extend outside the frame. Both profiles share this ASS file.
    compact = sum(width(cluster) for cluster in clusters) > 48
    max_units = 18 if compact else 12
    def boundary(index: int) -> bool:
        before, after = clusters[index - 1], clusters[index]
        if (after.isspace() or unicodedata.category(before[0]) in ('Ps', 'Pi')
                or unicodedata.category(after[0]).startswith('P')):
            return False
        # Keep ordinary Latin words and numbers intact when there is another
        # feasible boundary; oversized words still need a forced break.
        return not (before[0].isascii() and before[0].isalnum()
                    and after[0].isascii() and after[0].isalnum())

    lines: list[str] = []
    start = 0
    while start < len(clusters):
        end, units = start, 0
        while end < len(clusters) and (end == start or units + width(clusters[end]) <= max_units):
            units += width(clusters[end])
            end += 1
        if end < len(clusters):
            choices = [index for index in range(start + 1, end + 1) if boundary(index)]
            if choices:
                end = choices[-1]
            elif end > start + 1 and unicodedata.category(clusters[end][0]).startswith('P'):
                end -= 1
        if any(highlighted[start:end]):
            segments = []
            mode = None
            for offset in range(start, end):
                flag = highlighted[offset]
                if flag != mode:
                    segments.append((r'{\1c' + HIGHLIGHT_COLOR + '}') if flag else (r'{\1c' + DEFAULT_PRIMARY_COLOR + '}'))
                    mode = flag
                segments.append(ass_text(clusters[offset]))
            lines.append(''.join(segments))
        else:
            lines.append(ass_text(''.join(clusters[start:end])))
        start = end
    return (r'{\fs10}' if compact else '') + r'\N'.join(lines)


def ass_document(cues: list[dict], style: str = 'standard') -> str:
    # Match FFmpeg's default SRT-derived style and the previous force_style values.
    if style not in STYLE_HEADERS:
        raise ValueError('Invalid caption style')
    style_line = STYLE_HEADERS[style] or 'Style: Default,Arial,18,&Hffffff,&Hffffff,&H0,&H0,0,0,0,0,100,100,0,0,1,1,0,2,10,10,35,1'
    header = f'''[Script Info]
ScriptType: v4.00+
PlayResX: 384
PlayResY: 288
ScaledBorderAndShadow: yes
YCbCr Matrix: None

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{style_line}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
'''
    events = []
    for cue in cues:
        # ASS stores centiseconds; both ends round down so adjacent cues do not overlap.
        start = cue['startMs'] // 10
        end = cue['endMs'] // 10
        ranges = cue.get('highlights') or None
        events.append(f"Dialogue: 0,{ass_timestamp(start)},{ass_timestamp(end)},Default,,0,0,0,,{ass_wrapped_text(cue['text'], ranges)}")
    return header + '\n'.join(events) + '\n'


def render(source: Path, target: Path, edit: dict, quality: str, check_cancel=None, work_dir: Path | None = None) -> None:
    if source.resolve() == target.resolve() or (source.exists() and target.exists() and os.path.samefile(source, target)):
        raise ValueError('Output must differ from source')
    if quality not in ('preview', 'export'):
        raise ValueError('Invalid output quality')
    start, end = edit['inMs'], edit['outMs']
    if type(start) is not int or type(end) is not int or start < 0 or end <= start:
        raise ValueError('Invalid edit interval')
    if edit.get('layout', 'contain') not in ('contain', 'cover'):
        raise ValueError('Invalid layout')
    style = edit.get('style', 'standard')
    if style not in STYLES:
        raise ValueError('Invalid caption style')
    probe_args = ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'json', str(source)]
    probe = (run_cancellable(probe_args, check_cancel=check_cancel, capture_output=True, text=True, timeout=30)
             if check_cancel else subprocess.run(probe_args, capture_output=True, text=True, check=True, timeout=30))
    duration = float(json.loads(probe.stdout)['format']['duration'])
    if end > round(duration * 1000):
        raise ValueError('Edit exceeds source duration')
    cues = project_cues(edit.get('cues', []), start, end)
    for index, cue in enumerate(cues):
        if not isinstance(cue['text'], str) or any(c in cue['text'] for c in '\x00\r\n') or len(cue['text']) > 100:
            raise ValueError('Invalid subtitle text')
        if cue['endMs'] - cue['startMs'] < 10:
            raise ValueError('Subtitle duration must be at least 10 ms')
        for span in cue.get('highlights') or []:
            if (not isinstance(span, (list, tuple)) or len(span) != 2
                    or not all(type(v) is int for v in span)
                    or not 0 <= span[0] < span[1] <= len(cue['text'])):
                raise ValueError('Invalid highlight range')
        if index and cues[index - 1]['endMs'] > cue['startMs']:
            raise ValueError('Overlapping subtitles')
    width, height = (540, 960) if quality == 'preview' else (1080, 1920)
    mode = 'decrease' if edit.get('layout', 'contain') == 'contain' else 'increase'
    # Scale according to display aspect ratio (including non-square source pixels),
    # then mark the output square-pixel before padding or cropping.
    wider = f'gt(dar,{width}/{height})'
    if mode == 'decrease':
        scaled_width = f'if({wider},{width},max(2,trunc({height}*dar/2)*2))'
        scaled_height = f'if({wider},max(2,trunc({width}/dar/2)*2),{height})'
        fit = f"scale=w='{scaled_width}':h='{scaled_height}',setsar=1,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2"
    else:
        # Crop in source coordinates first to keep intermediate sizes bounded.
        cropped_width = f'if({wider},max(2,trunc(ih*{width}/{height}/sar/2)*2),iw)'
        cropped_height = f'if({wider},ih,max(2,trunc(iw*sar*{height}/{width}/2)*2))'
        fit = f"crop=w='{cropped_width}':h='{cropped_height}',scale={width}:{height},setsar=1"
    with (nullcontext(str(work_dir)) if work_dir is not None else tempfile.TemporaryDirectory()) as temp:
        subtitle = Path(temp) / 'captions.ass'
        subtitle.write_text(ass_document(cues, style), encoding='utf-8')
        # Keep a safe fixed filename and use cwd to avoid FFmpeg filter path escaping.
        video = f'[0:v]trim=start={start/1000}:end={end/1000},setpts=PTS-{start/1000}/TB,{fit},fps=30'
        if cues:
            video += ',subtitles=captions.ass'
        video += '[v]'
        audio = (f'[0:a]atrim=start={start/1000}:end={end/1000},'
                 f'asetpts=PTS-{start/1000}/TB,aresample=48000:async=1:first_pts=0,'
                 f'apad,atrim=duration={(end-start)/1000}[a]')
        command = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-i', str(source.resolve()),
                        '-filter_complex', video + ';' + audio, '-map', '[v]', '-map', '[a]',
                        '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
                        '-c:a', 'aac', '-movflags', '+faststart', str(target.resolve())]
        if check_cancel:
            run_cancellable(command, check_cancel=check_cancel, cwd=temp)
        else:
            subprocess.run(command, cwd=temp, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('edit', type=Path)
    parser.add_argument('target', type=Path)
    parser.add_argument('--quality', choices=['preview', 'export'], default='preview')
    args = parser.parse_args()
    render(args.source, args.target, json.loads(args.edit.read_text(encoding='utf-8')), args.quality)


if __name__ == '__main__':
    main()
