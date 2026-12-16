import importlib.util
import subprocess
import sys
import tempfile
import unittest
import wave
from array import array
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'workers/media'))

spec = importlib.util.spec_from_file_location('extract_audio', Path(__file__).resolve().parents[1] / 'workers/media/extract_audio.py')
extract = importlib.util.module_from_spec(spec)
spec.loader.exec_module(extract)


class AudioTimelineTest(unittest.TestCase):
    def test_audio_delay_is_preserved_in_wav(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, output = Path(tmp) / 'delayed.mp4', Path(tmp) / 'audio.wav'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=s=320x180:r=30:d=3',
                            '-itsoffset', '1', '-f', 'lavfi', '-i', 'sine=frequency=1000:duration=1',
                            '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
            extract.extract_audio(source, output)
            with wave.open(str(output), 'rb') as audio:
                self.assertEqual((audio.getnchannels(), audio.getframerate(), audio.getsampwidth()), (1, 16000, 2))
                samples = array('h', audio.readframes(audio.getnframes()))
            self.assertLess(max(abs(x) for x in samples[:8000]), 30)
            self.assertGreater(max(abs(x) for x in samples[17600:24000]), 1000)

    def test_rejects_output_overwriting_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'audio.wav'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'sine=duration=1', str(source)], check=True)
            with self.assertRaises(ValueError): extract.extract_audio(source, source)
