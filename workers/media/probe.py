"""Inspect and validate a media asset before it enters the processing pipeline."""
from __future__ import annotations

import json
import math
import re
import shlex
import subprocess
from pathlib import Path

if __package__:
    from .cancellable_process import run_cancellable
else:
    from cancellable_process import run_cancellable

MAX_BYTES = 1024 ** 3


class MediaError(ValueError):
    def __init__(self, code: str, message: str, guidance: dict | None = None):
        super().__init__(message)
        self.code = code
        self.guidance = guidance or {}


INPUT_PLACEHOLDER = 'input.mp4'
OUTPUT_PLACEHOLDER = 'cutflow-input.mp4'
HDR_TRANSFERS = {'smpte2084', 'arib-std-b67'}
# Verified locally: zscale linear-light tonemapping produces bt709 tags accepted by inspect_metadata.
HDR_TO_SDR_FILTER = ('zscale=tin=smpte2084:min=bt2020nc:pin=bt2020:t=linear:npl=100,'
                     'tonemap=tonemap=hable:desat=0,zscale=p=bt709:t=bt709:m=bt709:r=tv,format=yuv420p')
SDR_NORMALIZE_FILTER = 'scale=out_color_matrix=bt709:out_range=tv,format=yuv420p'
FIT_1080_FILTER = ("scale=w='min(iw,1920)':h='min(ih,1080)':force_original_aspect_ratio=decrease:"
                   'force_divisible_by=2,format=yuv420p')


def _encode_tail(crf: str = '20') -> list[str]:
    return ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', crf, '-profile:v', 'high',
            '-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709',
            '-c:a', 'aac', '-b:a', '192k', '-ar', '48000', '-movflags', '+faststart', OUTPUT_PLACEHOLDER]


def _ps_quote(arg: str) -> str:
    # PowerShell splits unquoted commas into arrays, treats () specially and parses
    # unquoted -name:value as a named parameter for script/function invocations.
    if arg.startswith('-') and ':' in arg:
        return "'" + arg.replace("'", "''") + "'"
    if re.search(r'[\s,()\[\]\'"]', arg):
        return "'" + arg.replace("'", "''") + "'"
    return arg


def transcode_guidance(code: str, metadata: dict | None = None) -> dict:
    """Build a local FFmpeg conversion recipe for a rejected source, never executing it here.

    The command uses placeholder local filenames so no server-side upload path or
    account detail is echoed back. Returns {} when transcoding cannot fix the rejection.
    """
    metadata = metadata or {}
    streams = metadata.get('streams') or []
    videos = [s for s in streams if s.get('codec_type') == 'video' and not (s.get('disposition') or {}).get('attached_pic')]
    audios = [s for s in streams if s.get('codec_type') == 'audio']
    video = videos[0] if videos else {}
    hdr = video.get('color_transfer') in HDR_TRANSFERS
    base_note = (f'在装有 FFmpeg 的电脑上把 {INPUT_PLACEHOLDER} 替换为你的原素材路径后运行，输出文件名为 '
                 f'{OUTPUT_PLACEHOLDER}，完成后在页面上重新选择 {OUTPUT_PLACEHOLDER} 上传。转码在本地进行，不会上传到服务器。')

    def recipe(video_filter: str, crf: str = '20') -> dict:
        args = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-i', INPUT_PLACEHOLDER,
                '-map', '0:v:0', '-map', '0:a:0']
        if video_filter:
            args += ['-vf', video_filter]
        args += _encode_tail(crf)
        return {'ffmpegCommand': ' '.join(shlex.quote(part) for part in args),
                'ffmpegArgs': args,
                'powershellCommand': ' '.join(_ps_quote(part) for part in args),
                'transcodeHint': base_note}

    if code == 'CODEC_UNSUPPORTED':
        # HEVC (including HDR phone footage), AV1/VP9 etc. Reject only when the input itself
        # has no video/audio streams to convert (handled by STREAM_UNSUPPORTED first).
        if not videos or not audios:
            return {}
        result = recipe(HDR_TO_SDR_FILTER if hdr else SDR_NORMALIZE_FILTER)
        if hdr:
            result['transcodeHint'] = ('检测到编码非 H.264 且带 HDR 色彩标记，下面命令会同时转为 H.264 (SDR BT.709) 与 AAC，'
                                      '需要 FFmpeg 带 zscale 和 tonemap 滤镜（大多数官方构建已包含）：') + base_note
        else:
            result['transcodeHint'] = ('HEVC/H.265 或其他编码不在本原型直接支持范围内，下面命令会转为 H.264 (yuv420p) 与 AAC：') + base_note
        return result
    if code == 'HDR_UNSUPPORTED':
        result = recipe(HDR_TO_SDR_FILTER)
        result['transcodeHint'] = ('HDR (PQ/HLG) 需要先映射到 SDR BT.709 亮度与色域，否则成片会发灰或过曝。下面命令使用 '
                                   'zscale + tonemap(hable) 转换，需要 FFmpeg 带 zscale 与 tonemap 滤镜：') + base_note
        return result
    if code == 'DIMENSION_UNSUPPORTED':
        if not videos or not audios:
            return {}
        result = recipe(FIT_1080_FILTER)
        result['transcodeHint'] = ('分辨率超过支持上限（长边 ≤1920、短边 ≤1080），下面命令会等比缩小到 1080p 内：') + base_note
        return result
    if code == 'SIZE_UNSUPPORTED':
        if not videos or not audios:
            return {}
        result = recipe(FIT_1080_FILTER, crf='23')
        result['transcodeHint'] = ('文件超过 1 GiB，下面命令会等比限制在 1080p 内并用 CRF 23 重新编码以减小体积'
                                   '（若压完仍超过 1 GiB 或时长本身超限，请裁剪片段后再上传）：') + base_note
        return result
    if code == 'CONTAINER_UNSUPPORTED':
        return {}
    return {}


def media_error_detail(exc: MediaError) -> dict:
    detail = {'code': exc.code, 'message': str(exc)}
    for key in ('ffmpegCommand', 'ffmpegArgs', 'powershellCommand', 'transcodeHint'):
        if key in exc.guidance:
            detail[key] = exc.guidance[key]
    return detail


def inspect_metadata(metadata: dict, size_bytes: int) -> dict:
    if size_bytes <= 0 or size_bytes > MAX_BYTES:
        raise MediaError('SIZE_UNSUPPORTED', '文件必须大于 0 且不超过 1 GiB。',
                         transcode_guidance('SIZE_UNSUPPORTED', metadata))
    fmt = metadata.get('format', {})
    formats = set(fmt.get('format_name', '').split(','))
    if not formats.intersection({'mov', 'mp4'}):
        raise MediaError('CONTAINER_UNSUPPORTED', '请使用 MP4 或 MOV 文件。',
                         transcode_guidance('CONTAINER_UNSUPPORTED', metadata))
    streams = metadata.get('streams', [])
    videos = [s for s in streams if s.get('codec_type') == 'video' and not s.get('disposition', {}).get('attached_pic')]
    audios = [s for s in streams if s.get('codec_type') == 'audio']
    if len(videos) != 1 or len(audios) != 1:
        raise MediaError('STREAM_UNSUPPORTED', '需要一条视频轨和一条音频轨。',
                         transcode_guidance('STREAM_UNSUPPORTED', metadata))
    video, audio = videos[0], audios[0]
    if video.get('codec_name') != 'h264' or audio.get('codec_name') != 'aac':
        code = 'CODEC_UNSUPPORTED'
        detail = '请转为 H.264 视频和 AAC 音频后重试。'
        if video.get('color_transfer') in HDR_TRANSFERS and video.get('codec_name') != 'h264':
            detail = '检测到非 H.264（如 HEVC/H.265）编码且带 HDR 色彩标记，请转为 H.264 (SDR) 与 AAC 后重试。'
        raise MediaError(code, detail, transcode_guidance(code, metadata))
    try:
        duration = float(fmt['duration'])
        width, height = int(video['width']), int(video['height'])
    except (KeyError, ValueError, TypeError):
        raise MediaError('INVALID_METADATA', '无法读取视频时长或尺寸。') from None
    if not math.isfinite(duration) or not 60 <= duration <= 1200:
        raise MediaError('DURATION_UNSUPPORTED', '视频时长需在 1 到 20 分钟之间。')
    if min(width, height) <= 0 or max(width, height) > 1920 or min(width, height) > 1080:
        raise MediaError('DIMENSION_UNSUPPORTED', '视频尺寸超出支持范围，请转为 1080p 或更低。',
                         transcode_guidance('DIMENSION_UNSUPPORTED', metadata))
    if video.get('color_transfer') in HDR_TRANSFERS:
        raise MediaError('HDR_UNSUPPORTED', '请先将 HDR 视频转为 SDR。',
                         transcode_guidance('HDR_UNSUPPORTED', metadata))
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
