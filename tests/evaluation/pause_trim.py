"""Semi-automatic pause-trim prototype: energy proposal -> human confirm -> render + EDL.

Why offline and separate from workers/media/render.py?
The production revision model is a single contiguous interval (inMs..outMs) whose
caption timeline and render_version=portrait-v3 are verified end-to-end. Switching
to multi-segment jump cuts changes timing, caption mapping and review behaviour, and
per docs/02-product.md belongs to "另行验证" requiring listening evaluation.

This tool implements the offline prototype so real authorized clips can be tested
and blind-reviewed before any production integration:
1. propose(): detect low-RMS silence windows on 16 kHz mono PCM (no extra deps), keep
   configurable head/tail safety buffers and minimum pause threshold, and never trim
   near a known transcript word/sentence boundary within protection margin.
2. confirm(): filter/adjust the proposal using a human decision list (keep/remove per
   pause id) plus explicit removal of specific pause ids (semi-automatic workflow).
3. render(): build an FFmpeg filtergraph (trim/atrim + concat) for the confirmed keep
   intervals at original speed, write the output MP4, and emit a time-mapping EDL
   (source ms -> output ms per kept segment) with measured output duration and
   mapping checks.

Output requires a licensed source and human listening review; synthetic test fixtures
only verify mechanical timing and EDL consistency.
"""
from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import tempfile
import wave
from array import array
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'workers' / 'media'))

from extract_audio import extract_audio  # noqa: E402

WINDOW_MS = 10
DEFAULT_MIN_PAUSE_MS = 600
DEFAULT_SILENCE_DB = -42.0
DEFAULT_EDGE_BUFFER_MS = 120
DEFAULT_WORD_GUARD_MS = 40


def rms_dbfs(samples: array, offset: int, count: int) -> float:
    if count <= 0:
        return -120.0
    energy = 0
    for i in range(offset, offset + count):
        energy += samples[i] * samples[i]
    rms = math.sqrt(energy / count)
    if rms <= 0:
        return -120.0
    return 20.0 * math.log10(rms / 32768.0)


def read_pcm_db(wav_path: Path) -> tuple[array, int, list[float]]:
    with wave.open(str(wav_path), 'rb') as wf:
        channels, width, rate, frames = wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), wf.getnframes()
        if channels != 1 or width != 2:
            raise ValueError('Expected mono 16-bit PCM wav')
        raw = wf.readframes(frames)
    samples = array('h')
    samples.frombytes(raw)
    window_samples = max(1, rate * WINDOW_MS // 1000)
    levels = []
    for offset in range(0, len(samples), window_samples):
        levels.append(rms_dbfs(samples, offset, min(window_samples, len(samples) - offset)))
    return samples, rate, levels


def propose(source: Path, min_pause_ms: int = DEFAULT_MIN_PAUSE_MS, silence_db: float = DEFAULT_SILENCE_DB,
            edge_buffer_ms: int = DEFAULT_EDGE_BUFFER_MS, protected_intervals: list[tuple[int, int]] | None = None,
            work_dir: Path | None = None) -> dict:
    """Suggest long pauses for human review. Never applies edits by itself."""
    if min_pause_ms < 100 or edge_buffer_ms < 0:
        raise ValueError('min_pause_ms must be >=100 and edge_buffer_ms >=0')
    protected = [(int(a), int(b)) for a, b in (protected_intervals or []) if b > a]

    def overlaps_protected(a: int, b: int) -> bool:
        margin = DEFAULT_WORD_GUARD_MS
        return any(a < p_end - margin and b > p_start + margin for p_start, p_end in protected)

    with tempfile.TemporaryDirectory(prefix='cf-pause-', dir=str(work_dir) if work_dir else None) as tmp:
        wav = Path(tmp) / 'audio.wav'
        extract_audio(source, wav)
        _, rate, levels = read_pcm_db(wav)
    duration_ms = len(levels) * WINDOW_MS
    silent = [db <= silence_db for db in levels]
    pauses = []
    i = 0
    idx = 0
    while i < len(levels):
        if not silent[i]:
            i += 1
            continue
        j = i
        while j < len(levels) and silent[j]:
            j += 1
        start_ms, end_ms = i * WINDOW_MS, j * WINDOW_MS
        # Keep at least edge_buffer_ms of sound at file start and end.
        cut_start = max(start_ms, edge_buffer_ms)
        cut_end = min(end_ms, duration_ms - edge_buffer_ms)
        if cut_end - cut_start >= min_pause_ms and not overlaps_protected(cut_start, cut_end):
            pauses.append({'id': f'pause{idx}', 'inMs': cut_start, 'outMs': cut_end,
                           'durationMs': cut_end - cut_start, 'meanDb': round(sum(levels[i:j]) / (j - i), 2)})
            idx += 1
        i = j
    return {
        'source': str(source.resolve()), 'durationMs': duration_ms,
        'params': {'minPauseMs': min_pause_ms, 'silenceDb': silence_db,
                   'edgeBufferMs': edge_buffer_ms, 'windowMs': WINDOW_MS},
        'proposedPauses': pauses, 'status': 'PROPOSAL_ONLY_NEEDS_HUMAN_CONFIRMATION',
    }


def confirm(proposal: dict, remove_ids: list[str] | None = None) -> list[dict]:
    """Turn human-approved pause ids into sorted, merged removal intervals.

    remove_ids=None accepts every proposed pause; a list removes only those ids;
    an empty list removes nothing.
    """
    proposed = {p['id']: p for p in proposal['proposedPauses']}
    ids = list(proposed.keys()) if remove_ids is None else list(remove_ids)
    unknown = set(ids) - set(proposed)
    if unknown:
        raise ValueError(f'Unknown pause ids: {sorted(unknown)}')
    remove_set = set(ids)
    removals = sorted((p['inMs'], p['outMs']) for p in proposal['proposedPauses'] if p['id'] in remove_set)
    merged: list[tuple[int, int]] = []
    for start, end in removals:
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return [{'inMs': a, 'outMs': b, 'removedMs': b - a} for a, b in merged]


def confirm_custom(proposal: dict, remove_ranges: list[tuple[int, int]] | list[dict]) -> list[dict]:
    """Explicit human-confirmed [inMs, outMs] intervals to remove (within source bounds)."""
    duration = proposal['durationMs']
    ranges = []
    for item in remove_ranges:
        a, b = (item['inMs'], item['outMs']) if isinstance(item, dict) else item
        a, b = int(a), int(b)
        if not (0 <= a < b <= duration):
            raise ValueError(f'Invalid removal interval {a}..{b} for duration {duration}')
        ranges.append((a, b))
    ranges.sort()
    merged: list[tuple[int, int]] = []
    for a, b in ranges:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return [{'inMs': a, 'outMs': b, 'removedMs': b - a} for a, b in merged]


def build_keep_segments(duration_ms: int, removals: list[dict], min_keep_ms: int = 100) -> list[tuple[int, int]]:
    """Complement of removals inside [0, duration_ms]."""
    cuts = sorted((r['inMs'], r['outMs']) for r in removals)
    keeps = []
    cursor = 0
    for a, b in cuts:
        if a > cursor:
            keeps.append((cursor, a))
        cursor = max(cursor, b)
    if cursor < duration_ms:
        keeps.append((cursor, duration_ms))
    filtered = [(a, b) for a, b in keeps if b - a >= min_keep_ms]
    if not filtered:
        raise ValueError('No keep segments remain after trimming')
    return filtered


def build_edl(keeps: list[tuple[int, int]]) -> list[dict]:
    out_cursor = 0
    entries = []
    for seg_id, (src_a, src_b) in enumerate(keeps):
        length = src_b - src_a
        entries.append({
            'segment': seg_id, 'sourceInMs': src_a, 'sourceOutMs': src_b,
            'outputInMs': out_cursor, 'outputOutMs': out_cursor + length, 'durationMs': length,
        })
        out_cursor += length
    return entries


def render(source: Path, target: Path, keeps: list[tuple[int, int]], crf: str = '20') -> None:
    if not keeps:
        raise ValueError('keeps must not be empty')
    if source.resolve() == target.resolve():
        raise ValueError('Output must differ from source')
    parts = []
    concat_labels = []
    for i, (a, b) in enumerate(keeps):
        s, e = a / 1000, b / 1000
        parts.append(f'[0:v:0]trim=start={s:.3f}:end={e:.3f},setpts=PTS-STARTPTS[v{i}]')
        parts.append(f'[0:a:0]atrim=start={s:.3f}:end={e:.3f},asetpts=PTS-STARTPTS,aresample=48000[a{i}]')
        concat_labels.append(f'[v{i}][a{i}]')
    filtergraph = ';'.join(parts) + ';' + ''.join(concat_labels) + f'concat=n={len(keeps)}:v=1:a=1[vout][aout]'
    cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-i', str(source.resolve()),
           '-filter_complex', filtergraph, '-map', '[vout]', '-map', '[aout]',
           '-c:v', 'libx264', '-preset', 'veryfast', '-crf', crf, '-pix_fmt', 'yuv420p', '-r', '30',
           '-c:a', 'aac', '-b:a', '160k', '-ar', '48000', '-movflags', '+faststart', str(target.resolve())]
    subprocess.run(cmd, check=True, capture_output=True, timeout=600)


def process(source: Path, out_video: Path, confirmed_removals: list[dict], proposal_info: dict | None = None) -> dict:
    # Determine source duration from ffprobe on presentation timeline.
    info = json.loads(subprocess.run(
        ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'json', str(source)],
        check=True, capture_output=True, text=True, encoding='utf-8', timeout=30).stdout)
    duration_ms = round(float(info['format']['duration']) * 1000)
    for r in confirmed_removals:
        if r['inMs'] < 0 or r['outMs'] > duration_ms or r['outMs'] <= r['inMs']:
            raise ValueError('Removal outside source duration')
    keeps = build_keep_segments(duration_ms, confirmed_removals)
    edl = build_edl(keeps)
    out_video.parent.mkdir(parents=True, exist_ok=True)
    render(source, out_video, keeps)
    measured = json.loads(subprocess.run(
        ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'json', str(out_video)],
        check=True, capture_output=True, text=True, encoding='utf-8', timeout=30).stdout)
    measured_ms = round(float(measured['format']['duration']) * 1000)
    expected_ms = edl[-1]['outputOutMs']
    removed_total = duration_ms - expected_ms
    return {
        'outputVideo': str(out_video), 'sourceDurationMs': duration_ms,
        'expectedOutputDurationMs': expected_ms, 'measuredOutputDurationMs': measured_ms,
        'durationErrorMs': measured_ms - expected_ms, 'removedTotalMs': removed_total,
        'keptSegments': len(keeps), 'edl': edl, 'proposalInfo': proposal_info,
        'status': 'OFFLINE_PROTOTYPE_REQUIRES_LISTENING_REVIEW',
        'note': '生产版本模型仍为单连续区间，本工具用于离线半自动去停顿素材与人工听感评测准备；时长误差容限参考 100 ms。',
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    prop = sub.add_parser('propose', help='Detect candidate pauses and write proposal JSON for human review')
    prop.add_argument('--source', type=Path, required=True)
    prop.add_argument('--out', type=Path, required=True)
    prop.add_argument('--min-pause-ms', type=int, default=DEFAULT_MIN_PAUSE_MS)
    prop.add_argument('--silence-db', type=float, default=DEFAULT_SILENCE_DB)
    prop.add_argument('--protected', type=Path, default=None,
                      help='Optional JSON list of {"inMs":..., "outMs":...} transcript/word intervals to protect')

    run = sub.add_parser('render', help='Render a human-confirmed removal list (JSON) and emit the EDL')
    run.add_argument('--source', type=Path, required=True)
    run.add_argument('--removals', type=Path, required=True,
                     help='JSON file containing a list of {"inMs":..., "outMs":...} or {"removeIds":[...]} with proposal')
    run.add_argument('--proposal', type=Path, default=None, help='Optional proposal JSON for pause-id selection')
    run.add_argument('--out-video', type=Path, required=True)
    run.add_argument('--edl-out', type=Path, required=True)

    args = parser.parse_args()
    if args.command == 'propose':
        protected = None
        if args.protected is not None:
            raw_protected = json.loads(args.protected.read_text(encoding='utf-8-sig'))
            if not isinstance(raw_protected, list) or not all(
                    isinstance(x, dict) and 'inMs' in x and 'outMs' in x for x in raw_protected):
                raise SystemExit('--protected must be a JSON list of {"inMs":..., "outMs":...} objects')
            protected = [(int(x['inMs']), int(x['outMs'])) for x in raw_protected]
        result = propose(args.source, min_pause_ms=args.min_pause_ms, silence_db=args.silence_db,
                         protected_intervals=protected)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({'ok': True, 'proposalPath': str(args.out), 'proposedCount': len(result['proposedPauses'])},
                         ensure_ascii=False))
    else:
        spec = json.loads(args.removals.read_text(encoding='utf-8-sig'))
        proposal_data = json.loads(args.proposal.read_text(encoding='utf-8-sig')) if args.proposal else None
        if isinstance(spec, dict) and 'removeIds' in spec:
            if proposal_data is None:
                raise SystemExit('--proposal is required when --removals contains removeIds')
            removals = confirm(proposal_data, remove_ids=spec['removeIds'])
        elif isinstance(spec, dict) and 'ranges' in spec:
            proposal_duration = proposal_data['durationMs'] if proposal_data else 10 ** 9
            removals = confirm_custom({'durationMs': proposal_duration}, spec['ranges'])
        elif isinstance(spec, list):
            duration_ms = proposal_data['durationMs'] if proposal_data else None
            if duration_ms is None:
                duration_ms = round(float(json.loads(subprocess.run(
                    ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'json', str(args.source)],
                    check=True, capture_output=True, text=True, encoding='utf-8').stdout)['format']['duration']) * 1000)
            removals = confirm_custom({'durationMs': duration_ms}, spec)
        else:
            raise SystemExit('--removals must be a list of ranges or an object with removeIds/ranges')
        result = process(args.source, args.out_video, removals)
        args.edl_out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({k: result[k] for k in ('outputVideo', 'expectedOutputDurationMs',
                                                 'measuredOutputDurationMs', 'durationErrorMs', 'removedTotalMs')},
                         ensure_ascii=False))


if __name__ == '__main__':
    main()
