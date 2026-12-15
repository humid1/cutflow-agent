import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('render', ROOT / 'workers/media/render.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class MediaTest(unittest.TestCase):
    def test_invalid_interval_is_rejected_before_running_ffmpeg(self):
        with self.assertRaises(ValueError):
            module.render(Path('missing.mp4'), Path('out.mp4'), {'inMs': 5, 'outMs': 5}, 'preview')

    def test_cue_intersection(self):
        cues = [{'startMs': 900, 'endMs': 1100, 'text': 'A'},
                {'startMs': 2000, 'endMs': 2100, 'text': 'B'}]
        self.assertEqual(module.project_cues(cues, 1000, 2000),
                         [{'startMs': 0, 'endMs': 100, 'text': 'A'}])

    def test_render_both_sizes(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = folder / 'source.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=30:d=3',
                            '-f', 'lavfi', '-i', 'sine=frequency=1000:duration=3', '-c:v', 'libx264',
                            '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(source)], check=True)
            edit = {'inMs': 500, 'outMs': 2500, 'layout': 'contain',
                    'cues': [{'startMs': 750, 'endMs': 1500, 'text': 'Test subtitle'}]}
            for quality, dimensions in [('preview', (540, 960)), ('export', (1080, 1920))]:
                output = folder / f'{quality}.mp4'
                module.render(source, output, edit, quality)
                probe = subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-show_format',
                                        '-of', 'json', str(output)], check=True, capture_output=True, text=True)
                info = json.loads(probe.stdout)
                video = next(s for s in info['streams'] if s['codec_type'] == 'video')
                self.assertEqual((video['width'], video['height']), dimensions)
                self.assertTrue(any(s['codec_type'] == 'audio' for s in info['streams']))
                self.assertAlmostEqual(float(info['format']['duration']), 2, delta=0.1)


if __name__ == '__main__':
    unittest.main()
