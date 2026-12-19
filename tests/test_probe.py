import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'workers/media'))

spec = importlib.util.spec_from_file_location('probe', Path(__file__).resolve().parents[1] / 'workers/media/probe.py')
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class ProbeTest(unittest.TestCase):
    def setUp(self):
        self.data = {'format': {'format_name': 'mov,mp4,m4a,3gp,3g2,mj2', 'duration': '60'},
                     'streams': [{'codec_type': 'video', 'codec_name': 'h264', 'width': 1920, 'height': 1080},
                                 {'codec_type': 'audio', 'codec_name': 'aac'}]}

    def test_supported_and_format_limits(self):
        self.assertEqual(probe.inspect_metadata(self.data, 100)['durationMs'], 60000)
        self.data['streams'][0]['codec_name'] = 'hevc'
        with self.assertRaises(probe.MediaError) as exc:
            probe.inspect_metadata(self.data, 100)
        self.assertEqual(exc.exception.code, 'CODEC_UNSUPPORTED')

    def test_invalid_dimensions_duration_and_missing_audio(self):
        self.data['streams'][0]['width'] = 3840
        with self.assertRaises(probe.MediaError): probe.inspect_metadata(self.data, 100)
        self.data['streams'][0]['width'] = 1920
        self.data['format']['duration'] = 'nan'
        with self.assertRaises(probe.MediaError): probe.inspect_metadata(self.data, 100)
        self.data['format']['duration'] = '60'
        self.data['streams'].pop()
        with self.assertRaises(probe.MediaError) as exc: probe.inspect_metadata(self.data, 100)
        self.assertEqual(exc.exception.code, 'STREAM_UNSUPPORTED')

    def test_rejects_empty_and_over_limit_sizes(self):
        for size in (0, 1024 ** 3 + 1):
            with self.subTest(size=size), self.assertRaises(probe.MediaError) as exc:
                probe.inspect_metadata(self.data, size)
            self.assertEqual(exc.exception.code, 'SIZE_UNSUPPORTED')

    def test_probe_real_corrupt_and_short_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / 'bad.mp4'
            bad.write_bytes(b'not a video')
            with self.assertRaises(probe.MediaError) as exc: probe.probe(bad)
            self.assertEqual(exc.exception.code, 'PROBE_FAILED')
            short = Path(tmp) / 'short.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=s=320x180:d=1',
                            '-f', 'lavfi', '-i', 'sine=duration=1', '-c:v', 'libx264', '-c:a', 'aac', str(short)], check=True)
            with self.assertRaises(probe.MediaError) as exc: probe.probe(short)
            self.assertEqual(exc.exception.code, 'DURATION_UNSUPPORTED')
