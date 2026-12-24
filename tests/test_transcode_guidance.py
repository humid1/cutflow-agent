"""FFmpeg conversion guidance for rejected imports (no server-side transcoding)."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from apps.api import main as api
from workers.media.probe import (MediaError, HDR_TO_SDR_FILTER, SDR_NORMALIZE_FILTER,
                                 inspect_metadata, transcode_guidance)


def make_hevc(path: Path, hdr: bool = False) -> None:
    args = ['ffmpeg', '-v', 'error', '-y',
            '-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=10:d=61',
            '-f', 'lavfi', '-i', 'sine=duration=61']
    if hdr:
        args += ['-vf', 'scale=in_range=full:out_color_matrix=bt2020nc:out_range=tv,format=yuv420p10le',
                 '-c:v', 'libx265', '-preset', 'ultrafast', '-tag:v', 'hvc1',
                 '-x265-params', 'pools=1:frame-threads=1:log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:range=limited']
    else:
        args += ['-c:v', 'libx265', '-preset', 'ultrafast',
                 '-x265-params', 'pools=1:frame-threads=1:log-level=error']
    args += ['-c:a', 'aac', str(path)]
    subprocess.run(args, check=True, capture_output=True, timeout=60)


class TranscodeGuidanceUnitTest(unittest.TestCase):
    def test_recipes_have_placeholders_only_and_skip_unfixable_errors(self):
        meta = {'format': {'format_name': 'mov,mp4', 'duration': '60'},
                'streams': [{'codec_type': 'video', 'codec_name': 'hevc', 'width': 1920, 'height': 1080},
                            {'codec_type': 'audio', 'codec_name': 'aac'}]}
        for code in ('CODEC_UNSUPPORTED', 'DIMENSION_UNSUPPORTED', 'SIZE_UNSUPPORTED'):
            guide = transcode_guidance(code, meta)
            self.assertIn('input.mp4', guide['ffmpegArgs'])
            self.assertIn('cutflow-input.mp4', guide['ffmpegArgs'])
            self.assertIn('-vf', guide['ffmpegArgs'])
            self.assertNotIn('\n', guide['ffmpegCommand'])
            self.assertNotIn('\r', guide['powershellCommand'])
        for code in ('DURATION_UNSUPPORTED', 'CONTAINER_UNSUPPORTED', 'PROBE_FAILED', 'STREAM_UNSUPPORTED', 'INVALID_METADATA'):
            self.assertEqual(transcode_guidance(code, meta), {})

    def test_hdr_and_powershell_quoting(self):
        hdr_meta = {'format': {'format_name': 'mov,mp4', 'duration': '60'},
                    'streams': [{'codec_type': 'video', 'codec_name': 'h264', 'width': 1920, 'height': 1080,
                                 'color_transfer': 'smpte2084'},
                                {'codec_type': 'audio', 'codec_name': 'aac'}]}
        with self.assertRaises(MediaError) as ctx:
            inspect_metadata(hdr_meta, 100)
        self.assertEqual(ctx.exception.code, 'HDR_UNSUPPORTED')
        guide = ctx.exception.guidance
        self.assertEqual(guide['ffmpegArgs'][guide['ffmpegArgs'].index('-vf') + 1], HDR_TO_SDR_FILTER)
        # In PowerShell an unquoted comma splits arguments into arrays; _ps_quote must wrap the filter.
        vf_pos = guide['powershellCommand'].index('-vf') + 4
        self.assertTrue(guide['powershellCommand'][vf_pos] in ("'", '"'), guide['powershellCommand'])
        self.assertIn('zscale', guide['transcodeHint'])

    def test_powershell_command_parses_into_expected_argv(self):
        pwsh = shutil.which('pwsh')
        if not pwsh:
            self.skipTest('pwsh is not installed')
        guide = transcode_guidance('CODEC_UNSUPPORTED', {
            'streams': [{'codec_type': 'video', 'codec_name': 'hevc', 'color_transfer': 'smpte2084'},
                        {'codec_type': 'audio', 'codec_name': 'aac'}]})
        # Invoke a real child process (not a PS function, which coerces numbers to int)
        # and verify sys.argv matches ffmpegArgs exactly.
        py = sys.executable
        tail = guide['powershellCommand'][len('ffmpeg '):]
        command_line = f"& '{py}' -c \"import sys,json; print(json.dumps(sys.argv[1:]))\" {tail}"
        out = subprocess.run([pwsh, '-NoProfile', '-Command', command_line], capture_output=True, text=True,
                             encoding='utf-8', timeout=30, check=True).stdout.strip()
        parsed = json.loads(out)
        self.assertEqual(parsed, guide['ffmpegArgs'][1:])


class RejectedUploadGuidanceIntegrationTest(unittest.TestCase):
    def _upload(self, client: TestClient, path: Path) -> dict:
        data = path.read_bytes()
        created = client.post('/api/local/uploads', json={'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()})
        self.assertEqual(created.status_code, 201, created.text)
        upload_id = created.json()['id']
        sent = client.patch(f'/api/local/uploads/{upload_id}', content=data,
                            headers={'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'})
        self.assertEqual(sent.status_code, 200)
        response = client.post(f'/api/local/uploads/{upload_id}/finish')
        self.assertEqual(response.status_code, 422, response.text)
        return response.json()['detail']

    def test_hevc_and_hdr_rejections_return_commands_that_produce_valid_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = {name: getattr(api.app.state, name, None) for name in ('auth', 'uploads')}
            api.app.state.auth = None
            api.app.state.uploads = api.LocalUploads(root / 'uploads')
            try:
                sdr_hevc, hdr_hevc = root / 'sdr-hevc.mp4', root / 'hdr-hevc.mp4'
                make_hevc(sdr_hevc, hdr=False)
                make_hevc(hdr_hevc, hdr=True)
                with TestClient(api.app) as client:
                    for source, expect_filter in ((sdr_hevc, SDR_NORMALIZE_FILTER), (hdr_hevc, HDR_TO_SDR_FILTER)):
                        with self.subTest(source=source.name):
                            detail = self._upload(client, source)
                            self.assertEqual(detail['code'], 'CODEC_UNSUPPORTED')
                            self.assertIn('transcodeHint', detail)
                            # Never leak the server's storage path or account identifiers.
                            self.assertNotIn(str(source), json.dumps(detail, ensure_ascii=False))
                            self.assertNotIn(str(api.app.state.uploads.root), json.dumps(detail, ensure_ascii=False))
                            self.assertEqual(detail['ffmpegArgs'][detail['ffmpegArgs'].index('-vf') + 1], expect_filter)
                            # Actually execute the returned argv locally and re-check with inspect_metadata.
                            args = ['ffmpeg' if a == 'ffmpeg' else
                                    str(source) if a == 'input.mp4' else
                                    str(root / ('converted-' + source.name)) if a == 'cutflow-input.mp4' else a
                                    for a in detail['ffmpegArgs']]
                            subprocess.run(args, check=True, capture_output=True, timeout=120)
                            converted = root / ('converted-' + source.name)
                            meta = json.loads(subprocess.run(
                                ['ffprobe', '-v', 'error', '-show_format', '-show_streams', '-of', 'json', str(converted)],
                                check=True, capture_output=True, text=True, encoding='utf-8').stdout)
                            checked = inspect_metadata(meta, converted.stat().st_size)
                            self.assertEqual(checked['videoCodec'], 'h264')
                            self.assertEqual(checked['audioCodec'], 'aac')
            finally:
                for name, value in original.items():
                    setattr(api.app.state, name, value)


if __name__ == '__main__':
    unittest.main()
