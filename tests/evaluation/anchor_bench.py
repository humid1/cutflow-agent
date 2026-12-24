"""Mechanical timing-anchor and processing-latency benchmark helpers (docs/07-delivery.md §3).

Two CLI subcommands:
- anchors: Measure flash (white box burst, via signalstats YMAX) and audio pulse
  (1 kHz tone, via silencedetect) positions in already-rendered preview/export MP4s
  against known ground-truth anchor times. Reports per-anchor error vs expected
  (source time - inMs), duration error, and max cross-version event difference in
  frames @30fps. Thresholds per delivery doc: <=100 ms vs truth on both versions,
  <=1 frame (33.33 ms) between versions.
- synth-source: Generate a black test video with white flash bursts and 1 kHz tone
  bursts at known timestamps for controlled anchor checks.

measure_latencies() / check_latency_targets() are library functions (for Python
scripts wrapping real analysis/export runs) reporting median, P95 (19th ascending
value when N=20 per docs/07-delivery.md) and failure counts.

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
    """Detect tone bursts by finding non-silent intervals via ffmpeg silencedetect."""
    out = subprocess.run(
        ['ffmpeg', '-hide_banner', '-i', str(video), '-af', 'silencedetect=noise=-35dB:d=0.04', '-f', 'null', '-'],
        check=True, capture_output=True, text=True, encoding='utf-8', timeout=180).stderr
    starts = [float(m.group(1)) for m in re.finditer(r'silence_start:\s*([0-9.]+)', out)]
    ends = [float(m.group(1)) for m in re.finditer(r'silence_end:\s*([0-9.]+)', out)]
    pulses = []
    cursor = 0.0
    for i, s in enumerate(starts):
        if s > cursor + 0.03:
            pulses.append(round(cursor, 4))
        if i < len(ends):
            cursor = ends[i]
    return pulses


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

    args = parser.parse_args()
    if args.command == 'synth-source':
        if args.duration <= 0:
            raise SystemExit('duration must be positive')
        make_synthetic_anchor_source(args.out, args.duration, args.anchors_ms)
        print(json.dumps({'ok': True, 'path': str(args.out)}, ensure_ascii=False))
    else:
        result = evaluate_anchor_media(args.anchors_ms, 0, args.in_ms, args.out_ms, args.preview, args.export)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result['mechanicalPass']:
            raise SystemExit(1)


if __name__ == '__main__':
    main()
