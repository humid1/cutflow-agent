"""Extract speech audio on the container's normalized presentation timeline."""
from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path

if __package__:
    from .cancellable_process import run_cancellable
else:
    from cancellable_process import run_cancellable


def extract_audio(source: Path, output: Path, check_cancel=None) -> None:
    """Output mono PCM at 16 kHz, padding silence before delayed audio."""
    command = ['ffprobe', '-v', 'error', '-show_entries', 'format=start_time', '-of', 'json', str(source)]
    probe = (run_cancellable(command, check_cancel=check_cancel, capture_output=True, text=True, timeout=30)
             if check_cancel else subprocess.run(command, check=True, capture_output=True, text=True, timeout=30))
    data = json.loads(probe.stdout)
    origin = float(data['format'].get('start_time', 0))
    if not math.isfinite(origin):
        raise ValueError('Invalid media start time')
    if source.resolve() == output.resolve():
        raise ValueError('Output must differ from source')
    # Preserve demux timestamps, shift the common origin to zero, then fill audio gaps.
    filters = f'asetpts=PTS-({origin:.9f})/TB,aresample=16000:async=1:first_pts=0'
    command = ['ffmpeg', '-v', 'error', '-y', '-copyts', '-i', str(source), '-map', '0:a:0',
               '-vn', '-af', filters, '-ac', '1', '-c:a', 'pcm_s16le', str(output)]
    if check_cancel:
        run_cancellable(command, check_cancel=check_cancel, timeout=300)
    else:
        subprocess.run(command, check=True, timeout=300)
