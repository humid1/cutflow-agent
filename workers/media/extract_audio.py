"""Extract speech audio on the container's normalized presentation timeline."""
from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path


def extract_audio(source: Path, output: Path) -> None:
    """Output mono PCM at 16 kHz, padding silence before delayed audio."""
    probe = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=start_time',
                            '-of', 'json', str(source)], check=True, capture_output=True, text=True, timeout=30)
    data = json.loads(probe.stdout)
    origin = float(data['format'].get('start_time', 0))
    if not math.isfinite(origin):
        raise ValueError('Invalid media start time')
    if source.resolve() == output.resolve():
        raise ValueError('Output must differ from source')
    # Preserve demux timestamps, shift the common origin to zero, then fill audio gaps.
    filters = f'asetpts=PTS-({origin:.9f})/TB,aresample=16000:async=1:first_pts=0'
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-copyts', '-i', str(source), '-map', '0:a:0',
                    '-vn', '-af', filters, '-ac', '1', '-c:a', 'pcm_s16le', str(output)],
                   check=True, timeout=300)
