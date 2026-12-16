"""Inspect and validate a media asset before it enters the processing pipeline."""
from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path

if __package__:
    from .cancellable_process import run_cancellable
else:
    from cancellable_process import run_cancellable

MAX_BYTES = 1024 ** 3


class MediaError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def inspect_metadata(metadata: dict, size_bytes: int) -> dict:
    if size_bytes <= 0 or size_bytes > MAX_BYTES:
        raise MediaError('SIZE_UNSUPPORTED', '文件必须大于 0 且不超过 1 GiB。')
    fmt = metadata.get('format', {})
    formats = set(fmt.get('format_name', '').split(','))
    if not formats.intersection({'mov', 'mp4'}):
        raise MediaError('CONTAINER_UNSUPPORTED', '请使用 MP4 或 MOV 文件。')
    streams = metadata.get('streams', [])
    videos = [s for s in streams if s.get('codec_type') == 'video' and not s.get('disposition', {}).get('attached_pic')]
    audios = [s for s in streams if s.get('codec_type') == 'audio']
    if len(videos) != 1 or len(audios) != 1:
        raise MediaError('STREAM_UNSUPPORTED', '需要一条视频轨和一条音频轨。')
    video, audio = videos[0], audios[0]
    if video.get('codec_name') != 'h264' or audio.get('codec_name') != 'aac':
        raise MediaError('CODEC_UNSUPPORTED', '请转为 H.264 视频和 AAC 音频后重试。')
    try:
        duration = float(fmt['duration'])
        width, height = int(video['width']), int(video['height'])
    except (KeyError, ValueError, TypeError):
        raise MediaError('INVALID_METADATA', '无法读取视频时长或尺寸。') from None
    if not math.isfinite(duration) or not 60 <= duration <= 1200:
        raise MediaError('DURATION_UNSUPPORTED', '视频时长需在 1 到 20 分钟之间。')
    if min(width, height) <= 0 or max(width, height) > 1920 or min(width, height) > 1080:
        raise MediaError('DIMENSION_UNSUPPORTED', '视频尺寸超出支持范围，请转为 1080p 或更低。')
    if video.get('color_transfer') in {'smpte2084', 'arib-std-b67'}:
        raise MediaError('HDR_UNSUPPORTED', '请先将 HDR 视频转为 SDR。')
    return {'durationMs': round(duration * 1000), 'width': width, 'height': height,
            'videoCodec': 'h264', 'audioCodec': 'aac', 'sizeBytes': size_bytes}


def probe(path: Path, check_cancel=None) -> dict:
    try:
        size = path.stat().st_size
        if size <= 0 or size > MAX_BYTES:
            raise MediaError('SIZE_UNSUPPORTED', '文件必须大于 0 且不超过 1 GiB。')
        command = ['ffprobe', '-v', 'error', '-show_format', '-show_streams', '-of', 'json', str(path)]
        result = (run_cancellable(command, check_cancel=check_cancel, capture_output=True, text=True,
                                  encoding='utf-8', errors='replace', timeout=30)
                  if check_cancel else subprocess.run(command, capture_output=True, text=True,
                                                       encoding='utf-8', errors='replace', timeout=30, check=True))
        return inspect_metadata(json.loads(result.stdout), size)
    except MediaError:
        raise
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        raise MediaError('PROBE_FAILED', '无法读取素材，请检查文件是否损坏。') from None
