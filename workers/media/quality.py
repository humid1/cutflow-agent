"""Check the mechanical properties of a rendered MP4 before publication."""
from __future__ import annotations

import json
import math
import subprocess
from fractions import Fraction
from pathlib import Path

if __package__:
    from .cancellable_process import run_cancellable
else:
    from cancellable_process import run_cancellable


def check_output(path: Path, expected_duration_ms: int, quality: str, check_cancel=None) -> None:
    if quality not in ('preview', 'export') or expected_duration_ms <= 0:
        raise ValueError('Invalid output expectations')
    try:
        probe_args = ['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(path)]
        result = (run_cancellable(probe_args, check_cancel=check_cancel, capture_output=True, text=True, timeout=30)
                  if check_cancel else subprocess.run(probe_args, check=True, capture_output=True, text=True, timeout=30))
        info = json.loads(result.stdout)
        videos = [s for s in info['streams'] if s['codec_type'] == 'video']
        audios = [s for s in info['streams'] if s['codec_type'] == 'audio']
        duration = float(info['format']['duration'])
        expected_size = (540, 960) if quality == 'preview' else (1080, 1920)
        if (len(videos) != 1 or len(audios) != 1 or videos[0]['codec_name'] != 'h264'
                or audios[0]['codec_name'] != 'aac' or (videos[0]['width'], videos[0]['height']) != expected_size
                or videos[0].get('sample_aspect_ratio') != '1:1'
                or Fraction(videos[0]['avg_frame_rate']) != 30
                or not math.isfinite(duration) or abs(duration * 1000 - expected_duration_ms) > 100):
            raise ValueError('Rendered output does not match profile')
        command = ['ffmpeg', '-v', 'error', '-xerror', '-i', str(path), '-map', '0:v:0', '-map', '0:a:0', '-f', 'null', '-']
        if check_cancel:
            run_cancellable(command, check_cancel=check_cancel, capture_output=True, timeout=300)
        else:
            subprocess.run(command, check=True, capture_output=True, timeout=300)
    except (subprocess.SubprocessError, OSError, KeyError, ValueError, TypeError, ZeroDivisionError) as exc:
        raise ValueError('Rendered output failed validation') from exc
