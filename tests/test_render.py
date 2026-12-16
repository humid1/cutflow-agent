import importlib.util
import json
import subprocess
import tempfile
import unittest
import wave
from array import array
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('render', ROOT / 'workers/media/render.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class MediaTest(unittest.TestCase):
    def test_clip_before_audio_still_contains_silent_audio_track(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source, output, decoded = folder / 'delayed.mp4', folder / 'cut.mp4', folder / 'silent.wav'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=s=320x180:r=30:d=4',
                            '-itsoffset', '2', '-f', 'lavfi', '-i', 'sine=frequency=1000:duration=1',
                            '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
            module.render(source, output, {'inMs': 0, 'outMs': 1000}, 'preview')
            info = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(output)],
                                             check=True, capture_output=True, text=True).stdout)
            audio = [stream for stream in info['streams'] if stream['codec_type'] == 'audio']
            self.assertEqual(len(audio), 1)
            self.assertAlmostEqual(float(audio[0]['duration']), 1, delta=0.1)
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(output), '-vn', '-ac', '1',
                            '-ar', '16000', '-c:a', 'pcm_s16le', str(decoded)], check=True)
            with wave.open(str(decoded), 'rb') as audio_file:
                samples = array('h', audio_file.readframes(audio_file.getnframes()))
            self.assertGreater(len(samples), 15000)
            self.assertLess(max(abs(x) for x in samples), 100)

    def test_delayed_audio_keeps_its_position_after_cut(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source, output, decoded = folder / 'delayed.mp4', folder / 'cut.mp4', folder / 'decoded.wav'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=s=320x180:r=30:d=3',
                            '-itsoffset', '1', '-f', 'lavfi', '-i', 'sine=frequency=1000:duration=1',
                            '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
            module.render(source, output, {'inMs': 500, 'outMs': 2500}, 'preview')
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(output), '-vn', '-ac', '1',
                            '-ar', '16000', '-c:a', 'pcm_s16le', str(decoded)], check=True)
            with wave.open(str(decoded), 'rb') as audio:
                samples = array('h', audio.readframes(audio.getnframes()))
            self.assertLess(max(abs(x) for x in samples[:4800]), 100)
            self.assertGreater(max(abs(x) for x in samples[9600:12800]), 1000)

    def test_invalid_interval_is_rejected_before_running_ffmpeg(self):
        with self.assertRaises(ValueError):
            module.render(Path('missing.mp4'), Path('out.mp4'), {'inMs': 5, 'outMs': 5}, 'preview')

    def test_refuses_source_overwrite_and_invalid_quality(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'source.mp4'
            source.write_bytes(b'original')
            with self.assertRaisesRegex(ValueError, 'differ'):
                module.render(source, source, {'inMs': 0, 'outMs': 1000}, 'preview')
            self.assertEqual(source.read_bytes(), b'original')
            with self.assertRaisesRegex(ValueError, 'quality'):
                module.render(source, Path(tmp) / 'output.mp4', {'inMs': 0, 'outMs': 1000}, 'other')

    def test_cue_intersection(self):
        cues = [{'startMs': 900, 'endMs': 1100, 'text': 'A'},
                {'startMs': 2000, 'endMs': 2100, 'text': 'B'}]
        self.assertEqual(module.project_cues(cues, 1000, 2000),
                         [{'startMs': 0, 'endMs': 100, 'text': 'A'}])

    def test_subtitle_is_visible_only_within_projected_interval(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, output = Path(tmp) / 'black.mp4', Path(tmp) / 'clip.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=black:s=320x180:r=30:d=4',
                            '-f', 'lavfi', '-i', 'sine=duration=4', '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
            module.render(source, output, {'inMs': 1000, 'outMs': 3000,
                          'cues': [{'startMs': 1500, 'endMs': 2500, 'text': 'Subtitle check'}]}, 'preview')
            def bright_pixels(second):
                frame = subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(second), '-i', str(output),
                                        '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'gray', '-'],
                                       check=True, capture_output=True).stdout
                return sum(pixel > 100 for pixel in frame)
            self.assertLess(bright_pixels(0.2), 50)
            self.assertGreater(bright_pixels(1), 100)
            self.assertLess(bright_pixels(1.8), 50)

    def test_special_subtitle_text_does_not_change_alignment_or_hide_markup(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, output = Path(tmp) / 'black.mp4', Path(tmp) / 'special.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=black:s=320x180:r=30:d=3',
                            '-f', 'lavfi', '-i', 'sine=duration=3', '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
            cues = [{'startMs': 0, 'endMs': 1000, 'text': 'X'},
                    {'startMs': 1000, 'endMs': 2000, 'text': '<i>X</i>'},
                    {'startMs': 2000, 'endMs': 3000, 'text': r'{\an8}A\NB'}]
            module.render(source, output, {'inMs': 0, 'outMs': 3000, 'cues': cues}, 'preview')
            def bounds(second):
                frame = subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(second), '-i', str(output),
                                        '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'gray', '-'],
                                       check=True, capture_output=True).stdout
                points = [(i % 540, i // 540) for i, pixel in enumerate(frame) if pixel > 100]
                self.assertTrue(points)
                return min(x for x, _ in points), max(x for x, _ in points), min(y for _, y in points), max(y for _, y in points)
            plain, html, special = bounds(0.5), bounds(1.5), bounds(2.5)
            self.assertGreater(html[1] - html[0], (plain[1] - plain[0]) * 2)
            self.assertGreater(special[2], 400, 'ASS alignment text must not move the subtitle to the top')
            self.assertLess(special[3] - special[2], 100, 'A literal backslash-N must not create a new line')

    def test_ass_text_escapes_controls_and_preserves_punctuation(self):
        self.assertEqual(module.ass_text(r'{\an8}<i>A</i>\N'), '\\{\\\u2060an8\\}<i>A</i>\\\u2060N')
        self.assertEqual(module.ass_timestamp(12345), '0:02:03.45')
        document = module.ass_document([{'startMs': 1, 'endMs': 11, 'text': 'A'},
                                        {'startMs': 11, 'endMs': 21, 'text': 'B'}])
        self.assertIn('0:00:00.00,0:00:00.01', document)
        self.assertIn('0:00:00.01,0:00:00.02', document)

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
