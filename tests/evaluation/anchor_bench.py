"""Mechanical timing-anchor and processing-latency benchmark helpers (docs/07-delivery.md §3).

CLI subcommands:
- anchors: Measure flash (white box burst, via signalstats YMAX) and audio pulse
  (1 kHz tone, via silencedetect) positions in already-rendered preview/export MP4s
  against known ground-truth anchor times (<=100 ms vs truth, <=1 frame cross-version).
- synth-source: Generate a synthetic flash+pulse anchor video.
- subtitle-anchors: Verify human subtitle anchors on external SRT and/or burned-in
  captions (by frame difference against a subtitle-free render of identical pixels).
- synth-t11: Generate a rotation + VFR + A/V-skew T11 baseline MP4 with color markers.
- t11: Verify rotation metadata, upright orientation (marker vector angles), VFR,
  original A/V offset preservation (pulse - flash skew), flash timing, duration and
  cross-version difference on rendered preview/export MP4s.

measure_latencies() / check_latency_targets() are library functions (for Python
scripts wrapping real analysis/export runs) reporting median, P95 (19th ascending
value when N=20 per docs/07-delivery.md) and failure counts. See also
latency_bench.py for an executable preloaded-model benchmark runner.

Hardware/fps/source specifics of a real benchmark must be recorded in the run report;
synthetic CI runs never count as delivery acceptance.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'workers' / 'media'))

FPS = 30
MAX_ANCHOR_ERROR_MS = 100
MAX_DURATION_ERROR_MS = 100
MAX_CROSS_VERSION_FRAMES = 1.0
OFFICIAL_RUNS = 20


def frame_luma_series(video: Path, crop_box: tuple[int, int, int, int] | None = None,
                      field: str = 'YMAX') -> list[float]:
    """Per-frame signalstats luminance field (YMAX default so small flash boxes or letterboxed
    renders are not diluted below YAVG thresholds)."""
    if field not in ('YMAX', 'YAVG', 'YHIGH'):
        raise ValueError('unsupported luma field')
    vf = 'signalstats,metadata=print:file=-'
    if crop_box is not None:
        x, y, w, h = crop_box
        vf = f'crop={w}:{h}:{x}:{y},' + vf
    args = ['ffmpeg', '-v', 'error', '-i', str(video), '-an', '-vf', vf, '-f', 'null', '-']
    out = subprocess.run(args, check=True, capture_output=True, text=True, encoding='utf-8', timeout=180).stdout
    key = f'lavfi.signalstats.{field}='
    values = [float(line.split(key)[1].strip()) for line in out.splitlines() if key in line]
    if not values:
        raise ValueError('signalstats produced no luminance samples')
    return values


def pulse_times_seconds(video: Path) -> list[float]:
    """Detect tone bursts by finding non-silent intervals via ffmpeg silencedetect.

    Uses intervals [0, s0), [e0, s1), ..., [e_last, duration) that are at least 30 ms long,
    so a trailing burst ending at EOF (or a burst followed by silence) is reported once.
    """
    proc = subprocess.run(
        ['ffmpeg', '-hide_banner', '-i', str(video), '-af', 'silencedetect=noise=-35dB:d=0.04', '-f', 'null', '-'],
        check=True, capture_output=True, text=True, encoding='utf-8', timeout=180)
    starts = [float(m.group(1)) for m in re.finditer(r'silence_start:\s*([0-9.]+)', proc.stderr)]
    ends = [float(m.group(1)) for m in re.finditer(r'silence_end:\s*([0-9.]+)', proc.stderr)]
    dur_out = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'json', str(video)],
        check=True, capture_output=True, text=True, encoding='utf-8', timeout=30).stdout
    total = float(json.loads(dur_out)['format']['duration'])

    intervals = []
    cursor = 0.0
    for i, s in enumerate(starts):
        if s > cursor:
            intervals.append((cursor, s))
        if i < len(ends):
            cursor = max(cursor, ends[i])
    if total > cursor:
        intervals.append((cursor, total))
    return [round(left, 4) for left, right in intervals if right - left >= 0.03]


def flash_times_seconds(video: Path, threshold: float | None = None) -> list[float]:
    """Detect flash bursts via full-frame YMAX with an adaptive baseline threshold.

    Works regardless of letterbox padding or where the flash box sits in the frame: the
    threshold defaults to baseline + 0.5 * (peak - baseline), and each contiguous run of
    bright frames is reported once at its first frame time (n / FPS).
    """
    ys = frame_luma_series(video, field='YMAX')
    baseline = statistics.median(ys)
    peak = max(ys)
    if peak - baseline < 20.0:
        return []
    cut = threshold if threshold is not None else baseline + 0.5 * (peak - baseline)
    starts = []
    prev_bright = False
    for index, value in enumerate(ys):
        bright = value >= cut
        if bright and not prev_bright:
            starts.append(round(index / FPS, 4))
        prev_bright = bright
    return starts


def make_synthetic_anchor_source(target: Path, duration_s: float, anchors_ms: list[int]) -> None:
    """Generate black video with white flash boxes and 1 kHz audio tone bursts at anchors_ms."""
    if not anchors_ms:
        raise ValueError('anchors_ms must not be empty')
    draw = ','.join(
        f"drawbox=x=20:y=20:w=100:h=100:color=white:t=fill:enable='between(t,{ms/1000:.3f},{(ms+100)/1000:.3f})'"
        for ms in anchors_ms
    )
    inputs = ['-f', 'lavfi', '-i', f'color=c=black:s=640x360:r=30:d={duration_s}']
    audio_parts = []
    for i, ms in enumerate(anchors_ms, start=1):
        inputs += ['-f', 'lavfi', '-i', 'sine=frequency=1000:duration=0.12:sample_rate=48000']
        audio_parts.append(f'[{i}:a]adelay={ms}[p{i}]')
    silence_idx = len(anchors_ms) + 1
    inputs += ['-f', 'lavfi', '-i', f'aevalsrc=0:d={duration_s}:s=48000']
    labels = ''.join(f'[p{i}]' for i in range(1, silence_idx)) + f'[{silence_idx}:a]'
    filtergraph = (f"[0:v]{draw},format=yuv420p[v];" + ';'.join(audio_parts) + ';' +
                  f'{labels}amix=inputs={len(anchors_ms) + 1}:normalize=0:duration=longest,'
                  f'atrim=duration={duration_s}[a]')
    cmd = ['ffmpeg', '-v', 'error', '-y', *inputs, '-filter_complex', filtergraph,
           '-map', '[v]', '-map', '[a]', '-c:v', 'libx264', '-preset', 'ultrafast', '-r', '30',
           '-c:a', 'aac', '-b:a', '128k', '-ar', '48000', str(target)]
    subprocess.run(cmd, check=True, capture_output=True, timeout=180)


def compare_anchor_times(expected_ms: list[int], observed_seconds: list[float]) -> dict:
    """Match expected anchors to distinct observed detections (one-to-one, nearest first)."""
    candidates = []
    for e_idx, expected in enumerate(expected_ms):
        for o_idx, t in enumerate(observed_seconds):
            candidates.append((abs(t * 1000 - expected), e_idx, o_idx))
    candidates.sort()
    used_e: dict[int, float] = {}
    used_o: set[int] = set()
    for _, e_idx, o_idx in candidates:
        if e_idx in used_e or o_idx in used_o:
            continue
        used_e[e_idx] = observed_seconds[o_idx]
        used_o.add(o_idx)
    rows = []
    for e_idx, expected in enumerate(expected_ms):
        obs = used_e.get(e_idx)
        rows.append({'expectedMs': expected, 'observedMs': (round(obs * 1000, 2) if obs is not None else None),
                     'errorMs': (round(obs * 1000 - expected, 2) if obs is not None else None)})
    errors = [abs(r['errorMs']) for r in rows if r['errorMs'] is not None]
    return {
        'anchors': rows,
        'missingCount': sum(1 for r in rows if r['errorMs'] is None),
        'extraCount': len(observed_seconds) - len(used_o),
        'maxAbsErrorMs': max(errors) if errors else None,
        'passes': len(errors) == len(expected_ms) and bool(errors) and max(errors) <= MAX_ANCHOR_ERROR_MS,
    }


def evaluate_anchor_media(expected_ms: list[int], source_duration_ms: int, in_ms: int, out_ms: int,
                          preview_path: Path, export_path: Path) -> dict:
    expected_rel = [t - in_ms for t in expected_ms if in_ms <= t < out_ms]
    expected_duration_ms = out_ms - in_ms
    versions = {}
    for name, path in (('preview', preview_path), ('export', export_path)):
        duration_info = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'json', str(path)],
            check=True, capture_output=True, text=True, encoding='utf-8', timeout=30).stdout
        actual_ms = float(json.loads(duration_info)['format']['duration']) * 1000
        flash_cmp = compare_anchor_times(expected_rel, flash_times_seconds(path))
        pulse_cmp = compare_anchor_times(expected_rel, pulse_times_seconds(path))
        versions[name] = {
            'durationMs': round(actual_ms, 2),
            'durationErrorMs': round(actual_ms - expected_duration_ms, 2),
            'durationPasses': abs(actual_ms - expected_duration_ms) <= MAX_DURATION_ERROR_MS,
            'flash': flash_cmp, 'audioPulse': pulse_cmp,
            'passes': abs(actual_ms - expected_duration_ms) <= MAX_DURATION_ERROR_MS
                      and flash_cmp['passes'] and pulse_cmp['passes'],
        }
    diffs_ms = []
    for channel in ('flash', 'audioPulse'):
        p_rows = versions['preview'][channel]['anchors']
        e_rows = versions['export'][channel]['anchors']
        for p_row, e_row in zip(p_rows, e_rows):
            if p_row['observedMs'] is not None and e_row['observedMs'] is not None:
                diffs_ms.append(abs(p_row['observedMs'] - e_row['observedMs']))
    max_frames = max(diffs_ms) / (1000 / FPS) if len(diffs_ms) == len(expected_rel) * 2 and diffs_ms else None
    cross_pass = max_frames is not None and max_frames <= MAX_CROSS_VERSION_FRAMES + 1e-9
    return {
        'fps': FPS, 'sourceDurationMs': source_duration_ms, 'expectedRelAnchorMs': expected_rel,
        'versions': versions, 'maxCrossVersionDeltaFrames': (round(max_frames, 4) if max_frames is not None else None),
        'crossVersionPasses': cross_pass,
        'mechanicalPass': bool(versions['preview']['passes'] and versions['export']['passes'] and cross_pass),
        'thresholds': {'anchorAbsErrorMs': MAX_ANCHOR_ERROR_MS, 'durationAbsErrorMs': MAX_DURATION_ERROR_MS,
                       'crossVersionMaxFramesAt30fps': MAX_CROSS_VERSION_FRAMES},
    }


def measure_latencies(run_fn, runs: int = OFFICIAL_RUNS) -> dict:
    if type(runs) is not int or not 1 <= runs <= 500:
        raise ValueError('runs must be an integer between 1 and 500')
    values = []
    failures = []
    for index in range(runs):
        t0 = time.monotonic()
        try:
            run_fn(index)
            values.append((time.monotonic() - t0) * 1000)
        except Exception as exc:  # noqa: BLE001 - record failure and continue benchmark
            failures.append({'run': index + 1, 'errorType': type(exc).__name__, 'message': str(exc)[:200]})
    ascending = sorted(values)
    median_ms = statistics.median(values) if values else None
    # docs/07-delivery.md specifies: P95 = 19th value in ascending order for 20 runs.
    # Generalized nearest-rank P95: ceil(0.95 * n), clamped to n.
    p95_ms = None
    if values:
        rank = max(1, math.ceil(0.95 * len(ascending)))
        p95_ms = ascending[min(len(ascending), rank) - 1]
    return {
        'requestedRuns': runs, 'successfulRuns': len(values), 'failureCount': len(failures),
        'complete20Runs': runs >= OFFICIAL_RUNS and len(values) >= OFFICIAL_RUNS,
        'medianMs': (round(median_ms, 2) if median_ms is not None else None),
        'p95Ms': (round(p95_ms, 2) if p95_ms is not None else None),
        'medianSeconds': (round(median_ms / 1000, 3) if median_ms is not None else None),
        'p95Seconds': (round(p95_ms / 1000, 3) if p95_ms is not None else None),
        'failures': failures,
    }


def check_latency_targets(analysis_ms: dict | None = None, export_ms: dict | None = None) -> dict:
    checks = {}
    for name, stats, limit_s in (('analysis', analysis_ms, 300), ('export', export_ms, 90)):
        if stats is None:
            continue
        med_s = stats['medianSeconds']
        ok = bool(stats['complete20Runs'] and stats['failureCount'] == 0
                  and med_s is not None and med_s <= limit_s)
        checks[name] = {'medianSeconds': med_s, 'p95Seconds': stats['p95Seconds'],
                        'targetMedianSeconds': limit_s, 'meetsTarget': ok}
    return {'targetsMet': bool(checks) and all(v['meetsTarget'] for v in checks.values()), 'items': checks}


# ---------------------------------------------------------------------------
# Human subtitle anchors (docs/07-delivery.md §3: 闪帧、音频脉冲和人工字幕锚点逐个核对)
# ---------------------------------------------------------------------------

_SRT_TIME_RE = re.compile(r'(\d+):(\d{1,2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d+):(\d{1,2}):(\d{2})[,.](\d{1,3})')


def _srt_ms(h: str, m: str, s: str, ms: str) -> int:
    frac = ms.ljust(3, '0')[:3]
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(frac)


def parse_srt(text: str) -> list[dict]:
    """Parse UTF-8 SRT into [{'startMs','endMs','text'}], validating order and bounds."""
    normalized = text.replace('\r\n', '\n').replace('\r', '\n').lstrip('﻿')
    blocks = re.split(r'\n\s*\n', normalized.strip()) if normalized.strip() else []
    cues = []
    for block in blocks:
        lines = [line for line in block.split('\n')]
        timing_idx = next((i for i, line in enumerate(lines) if _SRT_TIME_RE.search(line)), None)
        if timing_idx is None:
            raise ValueError('SRT block is missing a timing line')
        m = _SRT_TIME_RE.search(lines[timing_idx])
        start = _srt_ms(*m.group(1, 2, 3, 4))
        end = _srt_ms(*m.group(5, 6, 7, 8))
        if start < 0 or end <= start:
            raise ValueError('SRT cue has invalid interval')
        body = '\n'.join(line.strip() for line in lines[timing_idx + 1:]).strip()
        cues.append({'startMs': start, 'endMs': end, 'text': body})
    for prev, cur in zip(cues, cues[1:]):
        if cur['startMs'] < prev['endMs']:
            raise ValueError('SRT cues overlap or are out of order')
    return cues


def compare_srt_cues(expected_cues: list[dict], srt_path: Path) -> dict:
    """Match external SRT cues against human reference cues one-to-one."""
    srt_cues = parse_srt(srt_path.read_text(encoding='utf-8-sig'))
    obs_pairs = [(c['startMs'], c['endMs']) for c in srt_cues]
    exp_pairs = [(c['startMs'], c['endMs']) for c in expected_cues]
    candidates = []
    for i, (es, ee) in enumerate(exp_pairs):
        for j, (os, oe) in enumerate(obs_pairs):
            candidates.append((abs(es - os) + abs(ee - oe), i, j))
    candidates.sort()
    matched_e: dict[int, int] = {}
    used_o: set[int] = set()
    for _, i, j in candidates:
        if i not in matched_e and j not in used_o:
            matched_e[i] = j
            used_o.add(j)
    rows, start_errors, end_errors = [], [], []
    for i, (es, ee) in enumerate(exp_pairs):
        j = matched_e.get(i)
        if j is None:
            rows.append({'index': i, 'expectedStartMs': es, 'expectedEndMs': ee,
                         'observedStartMs': None, 'observedEndMs': None,
                         'startErrorMs': None, 'endErrorMs': None, 'absErrorMs': None})
        else:
            os, oe = obs_pairs[j]
            se, ee_err = os - es, oe - ee
            abs_err = max(abs(se), abs(ee_err))
            start_errors.append(abs(se))
            end_errors.append(abs(ee_err))
            rows.append({'index': i, 'expectedStartMs': es, 'expectedEndMs': ee,
                         'observedStartMs': os, 'observedEndMs': oe,
                         'startErrorMs': se, 'endErrorMs': ee_err, 'absErrorMs': abs_err})
    complete = len(rows) == len(srt_cues) and all(r['absErrorMs'] is not None for r in rows)
    max_err = max((r['absErrorMs'] for r in rows if r['absErrorMs'] is not None), default=None)
    return {
        'expectedCueCount': len(expected_cues), 'srtCueCount': len(srt_cues),
        'missingCount': sum(1 for r in rows if r['absErrorMs'] is None),
        'extraCount': len(srt_cues) - len(used_o),
        'startAbsError': distribution(start_errors), 'endAbsError': distribution(end_errors),
        'maxAbsErrorMs': max_err, 'rows': rows,
        'passes': bool(complete and expected_cues and max_err is not None
                       and max_err <= MAX_ANCHOR_ERROR_MS),
    }


def distribution(values: list[float]) -> dict:
    if not values:
        return {'count': 0, 'medianMs': None, 'maxMs': None}
    return {'count': len(values), 'medianMs': round(float(statistics.median(values)), 2),
            'maxMs': round(float(max(values)), 2)}


def _frame_diff_luma_series(video: Path, reference_no_subtitles: Path) -> list[float]:
    """Per-frame mean luma of abs(rendered - clean_reference) via FFmpeg blend=difference."""
    args = [
        'ffmpeg', '-v', 'error', '-i', str(video), '-i', str(reference_no_subtitles),
        '-filter_complex', '[0:v][1:v]blend=all_mode=difference,signalstats,metadata=print:file=-[o]',
        '-map', '[o]', '-f', 'null', '-',
    ]
    out = subprocess.run(args, check=True, capture_output=True, text=True,
                         encoding='utf-8', timeout=300).stdout
    key = 'lavfi.signalstats.YAVG='
    values = [float(line.split(key)[1].strip()) for line in out.splitlines() if key in line]
    if not values:
        raise ValueError('blend=difference produced no luma samples')
    return values


def burned_caption_intervals_ms(rendered_video: Path, clean_reference_video: Path,
                                min_gap_ms: int = 250) -> list[dict]:
    """Detect intervals where burned-in captions are visible by frame difference.

    Compares each frame against a subtitle-free render of the exact same pixels, so
    background motion does not affect detection. Adjacent active intervals separated by
    less than ``min_gap_ms`` are merged (keeps word-level caption flicker together).
    """
    values = _frame_diff_luma_series(rendered_video, clean_reference_video)
    ordered = sorted(values)
    baseline = ordered[max(0, len(ordered) // 10)]
    peak = max(values)
    if peak - baseline < 0.8:
        return []
    cut = baseline + max(0.5, 0.35 * (peak - baseline))
    raw = []
    start_idx = None
    for i, v in enumerate(values):
        active = v >= cut
        if active and start_idx is None:
            start_idx = i
        elif not active and start_idx is not None:
            raw.append((round(start_idx * 1000 / FPS), round(i * 1000 / FPS)))
            start_idx = None
    if start_idx is not None:
        raw.append((round(start_idx * 1000 / FPS), round(len(values) * 1000 / FPS)))
    merged: list[list[int]] = []
    for left, right in raw:
        if merged and left - merged[-1][1] < min_gap_ms:
            merged[-1][1] = right
        else:
            merged.append([left, right])
    return [{'startMs': l, 'endMs': r} for l, r in merged]


def compare_burned_captions(expected_cues: list[dict], rendered_video: Path,
                            clean_reference_video: Path) -> dict:
    obs = burned_caption_intervals_ms(rendered_video, clean_reference_video)
    candidates = []
    for i, e in enumerate(expected_cues):
        for j, o in enumerate(obs):
            candidates.append((abs(e['startMs'] - o['startMs']) + abs(e['endMs'] - o['endMs']), i, j))
    candidates.sort()
    matched_e: dict[int, int] = {}
    used_o: set[int] = set()
    for _, i, j in candidates:
        if i not in matched_e and j not in used_o:
            matched_e[i] = j
            used_o.add(j)
    rows, errors = [], []
    for i, e in enumerate(expected_cues):
        j = matched_e.get(i)
        if j is None:
            rows.append({'index': i, 'expectedStartMs': e['startMs'], 'expectedEndMs': e['endMs'],
                         'observedStartMs': None, 'observedEndMs': None, 'absErrorMs': None})
        else:
            o = obs[j]
            err = max(abs(o['startMs'] - e['startMs']), abs(o['endMs'] - e['endMs']))
            errors.append(err)
            rows.append({'index': i, 'expectedStartMs': e['startMs'], 'expectedEndMs': e['endMs'],
                         'observedStartMs': o['startMs'], 'observedEndMs': o['endMs'], 'absErrorMs': err})
    max_err = max(errors) if errors else None
    return {
        'expectedCueCount': len(expected_cues), 'observedIntervalCount': len(obs),
        'missingCount': sum(1 for r in rows if r['absErrorMs'] is None),
        'extraCount': len(obs) - len(used_o), 'maxAbsErrorMs': max_err, 'rows': rows,
        'passes': bool(expected_cues and max_err is not None and max_err <= MAX_ANCHOR_ERROR_MS
                       and len(obs) == len(expected_cues)),
    }


def evaluate_subtitle_anchors(expected_cues: list[dict], srt_path: Path | None = None,
                              rendered_versions: dict[str, tuple[Path, Path]] | None = None) -> dict:
    """Evaluate human subtitle anchors on external SRT and/or burned-in pixels.

    ``rendered_versions`` maps version label (e.g. ``preview``/``export``) to
    ``(rendered_mp4, subtitle_free_reference_mp4)`` rendered over the same interval.
    """
    srt_report = compare_srt_cues(expected_cues, srt_path) if srt_path is not None else None
    burned = {label: compare_burned_captions(expected_cues, vid, ref)
              for label, (vid, ref) in (rendered_versions or {}).items()}
    sub_reports = ([srt_report] if srt_report is not None else []) + list(burned.values())
    return {
        'thresholds': {'absErrorMs': MAX_ANCHOR_ERROR_MS},
        'srt': srt_report, 'burnedIn': burned,
        'passes': bool(sub_reports and all(r['passes'] for r in sub_reports)),
    }


# ---------------------------------------------------------------------------
# T11 baseline (rotation metadata, VFR, original A/V offset) mechanical check
# ---------------------------------------------------------------------------

def _stream_start_ms(path: Path) -> dict:
    out = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_entries', 'format=start_time:stream=codec_type,start_time', '-of', 'json', str(path)],
        check=True, capture_output=True, text=True, encoding='utf-8', timeout=30).stdout
    info = json.loads(out)
    result = {'containerStartMs': round(float(info['format'].get('start_time', 0)) * 1000, 2),
              'videoStartMs': None, 'audioStartMs': None}
    for s in info.get('streams', []):
        if s.get('start_time') is not None:
            value = round(float(s['start_time']) * 1000, 2)
            if s.get('codec_type') == 'video' and result['videoStartMs'] is None:
                result['videoStartMs'] = value
            elif s.get('codec_type') == 'audio' and result['audioStartMs'] is None:
                result['audioStartMs'] = value
    result['audioMinusVideoStartMs'] = (
        round(result['audioStartMs'] - result['videoStartMs'], 2)
        if result['audioStartMs'] is not None and result['videoStartMs'] is not None else None)
    return result


def _video_pts_offsets_ms(path: Path) -> list[float]:
    out = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'frame=best_effort_timestamp_time',
         '-of', 'json', str(path)],
        check=True, capture_output=True, text=True, encoding='utf-8', timeout=60).stdout
    frames = json.loads(out).get('frames', [])
    if not frames:
        return []
    t0 = float(frames[0]['best_effort_timestamp_time'])
    return [round((float(f['best_effort_timestamp_time']) - t0) * 1000, 3) for f in frames]


def _is_vfr(path: Path) -> tuple[bool, list[float]]:
    offsets = _video_pts_offsets_ms(path)
    gaps = {round(b - a, 1) for a, b in zip(offsets, offsets[1:])}
    return len(gaps) > 1, sorted(gaps)


def _display_dims(video: Path) -> tuple[int, int]:
    """Stream width/height after applying square-pixel SAR and display rotation metadata."""
    out = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_streams', '-of', 'json', str(video)],
        check=True, capture_output=True, text=True, encoding='utf-8', timeout=30).stdout
    s = json.loads(out)['streams'][0]
    w, h = int(s['width']), int(s['height'])
    sar = s.get('sample_aspect_ratio') or '1:1'
    try:
        sn, sd = sar.split(':')
        if int(sd) > 0:
            w = round(w * int(sn) / int(sd))
    except ValueError:
        pass
    rot = next((sd.get('rotation') for sd in s.get('side_data_list', []) if 'rotation' in sd), 0)
    if abs(int(rot or 0)) % 180 == 90:
        w, h = h, w
    return max(2, w), max(2, h)


def color_centroids_rgb(video: Path, at_seconds: float) -> dict[str, list[float] | None]:
    """Return square-pixel (cx, cy) centroids of red/lime/blue markers.

    Decodes with FFmpeg's default autorotation and SAR scaling (no non-uniform rescale),
    so marker-to-marker vectors are directly comparable across aspect ratios and padding.
    """
    vw, vh = _display_dims(video)
    raw = subprocess.run(
        ['ffmpeg', '-v', 'error', '-ss', f'{at_seconds:.4f}', '-i', str(video), '-frames:v', '1',
         '-vf', f'scale={vw}:{vh}:flags=bicubic,setsar=1', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'],
        check=True, capture_output=True, timeout=60).stdout
    if len(raw) < vw * vh * 3:
        raise ValueError(f'Could not decode frame at {at_seconds:.3f}s from {video.name}')
    targets = ('red', 'green', 'blue')
    out: dict[str, list[float] | None] = {}
    # Subsample by stride 2 on both axes; centroid ratios are unaffected and 4x faster.
    step = 2 if vw * vh > 400_000 else 1
    for name in targets:
        xs, ys = [], []
        for y in range(0, vh, step):
            base = y * vw * 3
            for x in range(0, vw, step):
                idx = base + x * 3
                r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
                if name == 'red' and r > 150 and g < 90 and b < 90:
                    xs.append(float(x))
                    ys.append(float(y))
                elif name == 'green' and g > 150 and r < 90 and b < 90:
                    xs.append(float(x))
                    ys.append(float(y))
                elif name == 'blue' and b > 150 and r < 90 and g < 90:
                    xs.append(float(x))
                    ys.append(float(y))
        out[name] = ([round(sum(xs) / len(xs), 3), round(sum(ys) / len(ys), 3)] if xs else None)
    return out


def make_t11_source(target: Path, duration_s: float, anchors_ms: list[int],
                    av_offset_ms: int = 350, rotation: int = 90, vfr: bool = True) -> dict:
    """Build a T11 baseline MP4 with rotation metadata, VFR, and A/V skew.

    Visual design (pre-rotation frame coordinates): top-left red square, top-right
    green square, bottom-left blue square. White flash boxes span the whole top band
    height=20 (never overlapping the three markers) at ``anchors_ms``. Audio tones
    (1 kHz, 120 ms) sound at ``anchors_ms + av_offset_ms``.
    """
    if not anchors_ms:
        raise ValueError('anchors_ms must not be empty')
    if rotation not in (0, 90, 180, 270):
        raise ValueError('rotation must be 0, 90, 180 or 270')
    flashes = ','.join(
        f"drawbox=x=0:y=0:w=iw:h=16:color=white:t=fill:enable='between(t,{ms/1000:.3f},{(ms+100)/1000:.3f})'"
        for ms in anchors_ms
    )
    # Markers placed inside the central region so they survive cover of 16:9 into 9:16.
    # Use lime (0,255,0) rather than CSS 'green' (0,128,0).
    vf = (f"drawbox=x='0.40*iw':y='0.20*ih':w='0.12*iw':h='0.20*ih':color=red:t=fill,"
          f"drawbox=x='0.50*iw':y='0.20*ih':w='0.12*iw':h='0.20*ih':color=lime:t=fill,"
          f"drawbox=x='0.40*iw':y='0.62*ih':w='0.12*iw':h='0.20*ih':color=blue:t=fill,"
          + flashes + ",format=yuv420p")
    if vfr:
        # Drop selected frames while preserving their original relative PTS gaps so the
        # result is genuinely variable frame rate (N-based setpts would flatten the gaps).
        vf += ",select='not(mod(n,2))+not(mod(n,3))'"
    vf += ',setpts=PTS-STARTPTS'
    inputs = ['-f', 'lavfi', '-i', f'color=c=black:s=640x360:r=30:d={duration_s}']
    audio_parts = []
    for i, ms in enumerate(anchors_ms, start=1):
        inputs += ['-f', 'lavfi', '-i', 'sine=frequency=1000:duration=0.12:sample_rate=48000']
        delay = max(0, ms + av_offset_ms)
        audio_parts.append(f'[{i}:a]adelay={delay}[p{i}]')
    silence_idx = len(anchors_ms) + 1
    inputs += ['-f', 'lavfi', '-i', f'aevalsrc=0:d={duration_s}:s=48000']
    labels = ''.join(f'[p{i}]' for i in range(1, silence_idx)) + f'[{silence_idx}:a]'
    filtergraph = (f'[0:v]{vf}[v];' + ';'.join(audio_parts) + ';'
                   f'{labels}amix=inputs={len(anchors_ms) + 1}:normalize=0:duration=longest,'
                   f'atrim=duration={duration_s}[a]')
    cmd = ['ffmpeg', '-v', 'error', '-y', *inputs, '-filter_complex', filtergraph,
           '-map', '[v]', '-map', '[a]', '-c:v', 'libx264', '-preset', 'ultrafast',
           '-pix_fmt', 'yuv420p']
    if vfr:
        cmd += ['-fps_mode', 'vfr']
    else:
        cmd += ['-r', '30']
    cmd += ['-c:a', 'aac', '-b:a', '128k', '-ar', '48000']
    tmp_out = target.with_name(target.stem + '.norot.mp4')
    subprocess.run(cmd + [str(tmp_out)], check=True, capture_output=True, timeout=180)
    try:
        if rotation != 0:
            help_text = subprocess.run(['ffmpeg', '-hide_banner', '-h', 'full'],
                                       check=True, capture_output=True, text=True, encoding='utf-8').stdout
            if '-display_rotation' in help_text:
                rc = ['ffmpeg', '-v', 'error', '-y', '-display_rotation', str(rotation),
                      '-i', str(tmp_out), '-map', '0', '-c', 'copy', str(target)]
            else:
                rc = ['ffmpeg', '-v', 'error', '-y', '-i', str(tmp_out), '-map', '0', '-c', 'copy',
                      '-metadata:s:v:0', f'rotate={rotation}', str(target)]
            subprocess.run(rc, check=True, capture_output=True, timeout=60)
        else:
            target.write_bytes(tmp_out.read_bytes())
    finally:
        tmp_out.unlink(missing_ok=True)

    probe_out = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(target)],
        check=True, capture_output=True, text=True, encoding='utf-8').stdout
    streams = json.loads(probe_out)['streams']
    vstream = next(s for s in streams if s['codec_type'] == 'video')
    rot = next((sd.get('rotation') for sd in vstream.get('side_data_list', []) if 'rotation' in sd), None)
    is_vfr_flag, gaps = _is_vfr(target)
    return {'path': str(target), 'codedRotationDegrees': rot, 'isVfr': is_vfr_flag,
            'frameGapsMsSample': gaps[:10], 'avOffsetMs': av_offset_ms,
            'streamStarts': _stream_start_ms(target), 'anchorsMs': anchors_ms}


def evaluate_t11_timing(source: Path, preview_path: Path, export_path: Path,
                        in_ms: int, out_ms: int, anchors_ms: list[int],
                        expected_av_offset_ms: int, expected_rotation: int = 0,
                        require_vfr: bool = False, layout: str = 'contain') -> dict:
    """Verify T11 mechanical conditions on already-rendered preview and export MP4s.

    Checks:
    - source actually carries the requested rotation metadata and (optionally) VFR gaps;
    - upright orientation: red/green/blue marker centroids in each rendered version
      match the FFmpeg-autorotated source frame sampled at the same source timestamp;
    - flash anchors land at ``anchor - inMs`` (±100 ms);
    - original A/V skew is PRESERVED: ``(pulse_time - flash_time)`` matches
      ``expected_av_offset_ms`` (±100 ms), rather than pulling audio to flash;
    - duration error ≤ 100 ms and preview/export cross-version difference ≤ 1 frame.
    """
    probe_out = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(source)],
        check=True, capture_output=True, text=True, encoding='utf-8').stdout
    vstream = next(s for s in json.loads(probe_out)['streams'] if s['codec_type'] == 'video')
    rot = next((sd.get('rotation') for sd in vstream.get('side_data_list', []) if 'rotation' in sd), 0)
    rot = int(rot or 0) % 360
    src_vfr, _ = _is_vfr(source)
    src_centroids = {str(t): color_centroids_rgb(source, (t + 250) / 1000.0) for t in anchors_ms
                     if in_ms <= t < out_ms - 400}
    # Track flash/pulse pairs per source anchor index so a pulse trimmed out at the tail
    # (or front for negative skew) never shifts subsequent flash-pulse pairings.
    all_rel_flash = [t - in_ms for t in anchors_ms if in_ms <= t < out_ms]
    tracked = [(t - in_ms, t - in_ms + expected_av_offset_ms) for t in anchors_ms
               if in_ms <= t < out_ms and in_ms <= t + expected_av_offset_ms < out_ms - 120]
    expected_rel_flash = all_rel_flash
    expected_rel_pulses = [b for _, b in tracked]
    tracked_rel_flash = [a for a, _ in tracked]
    expected_duration_ms = out_ms - in_ms
    versions = {}
    for name, path in (('preview', preview_path), ('export', export_path)):
        dur_out = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'json', str(path)],
            check=True, capture_output=True, text=True, encoding='utf-8', timeout=30).stdout
        dur_ms = float(json.loads(dur_out)['format']['duration']) * 1000
        dur_err = round(dur_ms - expected_duration_ms, 2)
        flash_cmp = compare_anchor_times(expected_rel_flash, flash_times_seconds(path))
        observed_flash = flash_times_seconds(path)
        pulse_cmp = compare_anchor_times(expected_rel_pulses, pulse_times_seconds(path))
        tracked_flash_cmp = compare_anchor_times(tracked_rel_flash, observed_flash)
        # A/V skew preserved per anchor: compare observed pulse - observed flash to expected_av_offset_ms.
        f_rows = tracked_flash_cmp['anchors']
        p_rows = pulse_cmp['anchors']
        skew_rows, skew_errors = [], []
        for f_row, p_row in zip(f_rows, p_rows):
            if f_row['observedMs'] is not None and p_row['observedMs'] is not None:
                measured_skew = round(p_row['observedMs'] - f_row['observedMs'], 2)
                err = round(measured_skew - expected_av_offset_ms, 2)
                skew_errors.append(abs(err))
                skew_rows.append({'expectedSkewMs': expected_av_offset_ms,
                                  'measuredSkewMs': measured_skew, 'errorMs': err})
            else:
                skew_rows.append({'expectedSkewMs': expected_av_offset_ms,
                                  'measuredSkewMs': None, 'errorMs': None})
        skew_pass = bool(skew_rows and len(skew_errors) == len(skew_rows)
                         and max(skew_errors) <= MAX_ANCHOR_ERROR_MS)
        # Orientation: compare angles (degrees) of marker-to-marker vectors in pixel space.
        orient_rows = []
        for t_str, ref_cent in src_centroids.items():
            rel_s = (int(t_str) - in_ms + 250) / 1000.0
            got = color_centroids_rgb(path, rel_s)
            angle_diffs = {}
            for a_name, b_name in (('red', 'green'), ('red', 'blue'), ('green', 'blue')):
                a1, b1 = ref_cent.get(a_name), ref_cent.get(b_name)
                a2, b2 = got.get(a_name), got.get(b_name)
                if a1 is None or b1 is None or a2 is None or b2 is None:
                    angle_diffs[f'{a_name}-{b_name}'] = None
                else:
                    v1x, v1y = b1[0] - a1[0], b1[1] - a1[1]
                    v2x, v2y = b2[0] - a2[0], b2[1] - a2[1]
                    cross = v1x * v2y - v1y * v2x
                    dot = v1x * v2x + v1y * v2y
                    angle_diffs[f'{a_name}-{b_name}'] = round(abs(math.degrees(math.atan2(cross, dot))), 2)
            valid = [v for v in angle_diffs.values() if v is not None]
            ref_pairs = sum(1 for pair in (('red', 'green'), ('red', 'blue'), ('green', 'blue'))
                            if ref_cent.get(pair[0]) is not None and ref_cent.get(pair[1]) is not None)
            ok_count = sum(1 for v in valid if v <= 6.0)
            min_needed = min(2, ref_pairs)
            orient_rows.append({'sourceMs': int(t_str), 'angleDiffsDeg': angle_diffs,
                                'passes': ok_count >= min_needed and min_needed >= 1})
        orientation_pass = bool(orient_rows) and all(r['passes'] for r in orient_rows)
        versions[name] = {
            'durationMs': round(dur_ms, 2), 'durationErrorMs': dur_err,
            'durationPasses': abs(dur_err) <= MAX_DURATION_ERROR_MS,
            'flash': flash_cmp, 'pulse': pulse_cmp,
            'avSkew': {'expectedMs': expected_av_offset_ms, 'rows': skew_rows,
                       'maxAbsErrorMs': max(skew_errors) if skew_errors else None, 'passes': skew_pass},
            'orientation': {'layout': layout, 'rows': orient_rows, 'passes': orientation_pass},
        }
        versions[name]['passes'] = bool(versions[name]['durationPasses'] and flash_cmp['passes']
                                        and pulse_cmp['passes'] and skew_pass and orientation_pass)
    cross_diffs = []
    for channel in ('flash', 'pulse'):
        for pr, er in zip(versions['preview'][channel]['anchors'], versions['export'][channel]['anchors']):
            if pr['observedMs'] is not None and er['observedMs'] is not None:
                cross_diffs.append(abs(pr['observedMs'] - er['observedMs']))
    expected_pairs_total = sum(len(versions['preview'][ch]['anchors']) + len(versions['export'][ch]['anchors'])
                               for ch in ('flash', 'pulse')) // 2
    max_frames = (max(cross_diffs) / (1000 / FPS)
                  if cross_diffs and len(cross_diffs) == expected_pairs_total else None)
    cross_pass = max_frames is not None and max_frames <= MAX_CROSS_VERSION_FRAMES + 1e-9
    return {
        'fps': FPS, 'inMs': in_ms, 'outMs': out_ms, 'expectedAvOffsetMs': expected_av_offset_ms,
        'sourceChecks': {
            'rotationDegrees': rot, 'expectedRotationDegrees': expected_rotation,
            'rotationMatches': (abs(rot) == abs(expected_rotation)) if expected_rotation else True,
            'isVfr': src_vfr, 'vfrRequirementMet': (src_vfr if require_vfr else True),
        },
        'versions': versions, 'maxCrossVersionDeltaFrames': (round(max_frames, 4) if max_frames is not None else None),
        'crossVersionPasses': cross_pass,
        'mechanicalPass': bool(versions['preview']['passes'] and versions['export']['passes']
                               and cross_pass and (abs(rot) == abs(expected_rotation) if expected_rotation else True)
                               and (src_vfr if require_vfr else True)),
        'scopeNotice': '合成 T11 基准只验证时间轴/旋转/VFR/音画偏移的机械处理；正式 T11 还需真机上传、选段、审片与导出证据。',
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    synth = sub.add_parser('synth-source', help='Generate a synthetic flash+pulse anchor test video')
    synth.add_argument('--out', type=Path, required=True)
    synth.add_argument('--duration', type=float, default=70.0)
    synth.add_argument('--anchors-ms', type=int, nargs='+', required=True)

    score = sub.add_parser('anchors', help='Score rendered preview/export against anchor timestamps')
    score.add_argument('--preview', type=Path, required=True)
    score.add_argument('--export', type=Path, required=True)
    score.add_argument('--in-ms', type=int, required=True)
    score.add_argument('--out-ms', type=int, required=True)
    score.add_argument('--anchors-ms', type=int, nargs='+', required=True)

    sub_a = sub.add_parser('subtitle-anchors', help='Verify human subtitle anchors on SRT and/or burned-in pixels')
    sub_a.add_argument('--expected', type=Path, required=True,
                       help='JSON array of {"startMs","endMs","text"} clip-relative cues')
    sub_a.add_argument('--srt', type=Path)
    sub_a.add_argument('--rendered', type=Path, help='Rendered MP4 with burned-in captions')
    sub_a.add_argument('--clean-reference', type=Path, help='Subtitle-free render of identical pixels')

    synth_t11 = sub.add_parser('synth-t11', help='Generate rotation + VFR + A/V offset T11 baseline MP4')
    synth_t11.add_argument('--out', type=Path, required=True)
    synth_t11.add_argument('--duration', type=float, default=70.0)
    synth_t11.add_argument('--anchors-ms', type=int, nargs='+', required=True)
    synth_t11.add_argument('--av-offset-ms', type=int, default=350)
    synth_t11.add_argument('--rotation', type=int, default=90, choices=[0, 90, 180, 270])
    synth_t11.add_argument('--no-vfr', action='store_true')

    t11 = sub.add_parser('t11', help='Score rendered preview/export on T11 rotation/VFR/A-V offset')
    t11.add_argument('--source', type=Path, required=True)
    t11.add_argument('--preview', type=Path, required=True)
    t11.add_argument('--export', type=Path, required=True)
    t11.add_argument('--in-ms', type=int, required=True)
    t11.add_argument('--out-ms', type=int, required=True)
    t11.add_argument('--anchors-ms', type=int, nargs='+', required=True)
    t11.add_argument('--av-offset-ms', type=int, required=True)
    t11.add_argument('--expected-rotation', type=int, default=90)
    t11.add_argument('--require-vfr', action='store_true')
    t11.add_argument('--layout', default='contain', choices=['contain', 'cover'])

    args = parser.parse_args()
    if args.command == 'synth-source':
        if args.duration <= 0:
            raise SystemExit('duration must be positive')
        make_synthetic_anchor_source(args.out, args.duration, args.anchors_ms)
        print(json.dumps({'ok': True, 'path': str(args.out)}, ensure_ascii=False))
    elif args.command == 'anchors':
        result = evaluate_anchor_media(args.anchors_ms, 0, args.in_ms, args.out_ms, args.preview, args.export)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result['mechanicalPass']:
            raise SystemExit(1)
    elif args.command == 'subtitle-anchors':
        if args.rendered is None and args.srt is None:
            raise SystemExit('Provide at least one of --srt or --rendered (+ --clean-reference)')
        if (args.rendered is None) != (args.clean_reference is None):
            raise SystemExit('--rendered and --clean-reference must be given together')
        expected = json.loads(args.expected.read_text(encoding='utf-8-sig'))
        rendered_versions = ({'rendered': (args.rendered, args.clean_reference)}
                             if args.rendered is not None else None)
        result = evaluate_subtitle_anchors(expected, srt_path=args.srt, rendered_versions=rendered_versions)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result['passes']:
            raise SystemExit(1)
    elif args.command == 'synth-t11':
        result = make_t11_source(args.out, args.duration, args.anchors_ms,
                                 av_offset_ms=args.av_offset_ms, rotation=args.rotation, vfr=not args.no_vfr)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        result = evaluate_t11_timing(args.source, args.preview, args.export, args.in_ms, args.out_ms,
                                     args.anchors_ms, args.av_offset_ms, expected_rotation=args.expected_rotation,
                                     require_vfr=args.require_vfr, layout=args.layout)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result['mechanicalPass']:
            raise SystemExit(1)


if __name__ == '__main__':
    main()
