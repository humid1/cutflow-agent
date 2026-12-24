"""Generate a reproducible 10-minute 1080p benchmark clip for latency benchmarking.

Why this exists: docs/07-delivery.md §3 fixes a "10 分钟 1080p 片" benchmark source.
Authorized creator footage cannot be fabricated or committed to the repository, so
this tool builds a deterministic benchmark load from caller-supplied audio clips
(e.g. CC0 Common Voice mp3 files already on disk) and a moving 1080p test pattern:

- Every input audio clip is normalized to 16 kHz mono WAV.
- Clips are concatenated in seeded shuffled orders (NOT a single 5 s loop, which would
  trigger Whisper repetition hallucinations or degenerate decode times), with a short
  pause between clips so VAD segments real utterances.
- Video is 1920x1080 testsrc2 at 30 fps (moving shapes + color bars, non-trivial to encode).

Scope notice: output ``syntheticLoad: true`` is embedded in the companion JSON manifest.
This is a reproducible machine-load fixture, NOT natural spoken word footage; its timing
results do not replace the authorized-clip benchmark required for formal release.
"""
from __future__ import annotations

import argparse
import json
import random
import subprocess
import tempfile
from pathlib import Path


def build_fixture(audio_dir: Path, target: Path, duration_s: float = 600.0,
                  pause_s: float = 1.0, seed: int = 42, glob: str = '*.mp3') -> dict:
    audio_dir = audio_dir.resolve()
    files = sorted(p for p in audio_dir.glob(glob) if p.is_file())
    if not files:
        raise FileNotFoundError(f'No audio files matching {glob!r} in {audio_dir}')
    target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix='cutflow-bench-fixture-') as tmp:
        work = Path(tmp)
        norm_wavs = []
        durations_ms = []
        dur_map = {}
        for i, src in enumerate(files):
            wav = work / f'clip-{i:03d}.wav'
            subprocess.run([
                'ffmpeg', '-v', 'error', '-y', '-i', str(src), '-vn', '-ac', '1', '-ar', '16000',
                '-c:a', 'pcm_s16le', str(wav)], check=True, capture_output=True, timeout=120)
            out = subprocess.run([
                'ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'json', str(wav)],
                check=True, capture_output=True, text=True, encoding='utf-8').stdout
            dur_ms = round(float(json.loads(out)['format']['duration']) * 1000)
            if dur_ms <= 200:
                continue
            norm_wavs.append(wav)
            durations_ms.append(dur_ms)
            dur_map[wav] = dur_ms
        if not norm_wavs:
            raise ValueError('All input audio clips were shorter than 200 ms')

        rng = random.Random(seed)
        sequence = []
        total_ms = 0
        target_ms = round(duration_s * 1000)
        pause_ms = round(pause_s * 1000)
        cycle = 0
        while total_ms < target_ms - pause_ms:
            order = list(range(len(norm_wavs)))
            rng.shuffle(order)
            cycle += 1
            for idx in order:
                sequence.append((norm_wavs[idx], cycle))
                total_ms += durations_ms[idx] + pause_ms
                if total_ms >= target_ms:
                    break

        # Build concat list over pre-normalized WAV segments (avoids OS command-length limits).
        silence_wav = work / 'pause.wav'
        subprocess.run([
            'ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
            f'anullsrc=r=16000:cl=mono:d={pause_s}', '-t', f'{pause_s:.3f}',
            '-c:a', 'pcm_s16le', str(silence_wav)], check=True, capture_output=True, timeout=30)

        list_file = work / 'concat.txt'
        lines = []
        remaining_ms = target_ms
        escaped_sil = str(silence_wav).replace("'", "'\\''")
        for wav_path, _ in sequence:
            escaped = str(wav_path).replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
            remaining_ms -= dur_map[wav_path]
            if remaining_ms <= 0:
                break
            lines.append(f"file '{escaped_sil}'")
            remaining_ms -= pause_ms
        list_file.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        full_wav = work / 'full.wav'
        subprocess.run([
            'ffmpeg', '-v', 'error', '-y', '-f', 'concat', '-safe', '0', '-i', str(list_file),
            '-t', f'{duration_s:.3f}', '-af', f'apad,atrim=duration={duration_s:.3f}',
            '-ar', '16000', '-ac', '1', '-c:a', 'pcm_s16le', str(full_wav)],
            check=True, capture_output=True, timeout=300)

        subprocess.run([
            'ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
            '-f', 'lavfi', '-i', f'testsrc2=s=1920x1080:r=30:d={duration_s:.3f}',
            '-i', str(full_wav),
            '-map', '0:v:0', '-map', '1:a:0',
            '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23', '-pix_fmt', 'yuv420p',
            '-profile:v', 'high', '-r', '30',
            '-c:a', 'aac', '-b:a', '128k', '-ar', '48000',
            '-t', f'{duration_s:.3f}', '-movflags', '+faststart', str(target)],
            check=True, timeout=900)

    info = subprocess.run([
        'ffprobe', '-v', 'error', '-show_entries', 'format=duration,size:stream=codec_type,width,height',
        '-of', 'json', str(target)], check=True, capture_output=True, text=True, encoding='utf-8').stdout
    fmt = json.loads(info)
    manifest = {
        'path': str(target),
        'durationMs': round(float(fmt['format']['duration']) * 1000),
        'sizeBytes': int(fmt['format']['size']),
        'syntheticLoad': True,
        'seed': seed,
        'pauseSeconds': pause_s,
        'sourceAudioClips': len(norm_wavs),
        'sourceAudioDirectory': str(audio_dir),
        'video': 'testsrc2 1920x1080 30fps libx264 crf23 high profile, AAC 128k 48kHz audio',
        'scopeNotice': '合成机器负载基准片（公开短语音重排 + testsrc2 运动画面），用于可复现耗时测试，不等同于授权自然口播原片。',
    }
    manifest_path = target.with_suffix('.fixture.json')
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audio-dir', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--duration', type=float, default=600.0)
    parser.add_argument('--pause-s', type=float, default=1.0)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--glob', default='*.mp3')
    args = parser.parse_args()
    info = build_fixture(args.audio_dir, args.out, args.duration, args.pause_s, args.seed, args.glob)
    print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
