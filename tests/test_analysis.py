import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'workers/media'))
spec = importlib.util.spec_from_file_location('analysis_pipeline', ROOT / 'workers/media/analyze.py')
analysis = importlib.util.module_from_spec(spec)
spec.loader.exec_module(analysis)


class AnalysisTest(unittest.TestCase):
    def test_pipeline_runs_real_probe_and_extract_with_stub_transcription(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'sample.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=s=160x90:r=1:d=60',
                            '-f', 'lavfi', '-i', 'sine=duration=60', '-c:v', 'libx264', '-c:a', 'aac',
                            str(source)], check=True)
            seen = []
            def fake_transcribe(path, duration, model, device):
                self.assertTrue(path.is_file())
                self.assertGreaterEqual(duration, 60000)
                seen.append(path)
                return {'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000,
                                       'text': '阴天的窗边布光很柔和。'}]}
            stages = []
            with patch.object(analysis, 'transcribe', side_effect=fake_transcribe):
                result = analysis.analyze(source, Path(tmp), '窗边布光', required_keyword='阴天', on_stage=stages.append)
            self.assertEqual(result['candidates'][0]['evidenceSentenceIds'], ['s1'])
            self.assertEqual(stages, ['probe', 'extract_audio', 'transcribe', 'select'])
            self.assertFalse(seen[0].exists())

    def test_failure_reports_stage_and_cleans_intermediate(self):
        seen = []
        def extract(source, path):
            path.write_text('temporary')
            seen.append(path)
        with patch.object(analysis, 'probe', return_value={'durationMs': 60000}), \
             patch.object(analysis, 'extract_audio', side_effect=extract), \
             patch.object(analysis, 'transcribe', side_effect=ValueError('no speech')):
            with self.assertRaises(analysis.AnalysisError) as exc:
                analysis.analyze(Path('source'), Path('model'), '主题')
        self.assertEqual(exc.exception.stage, 'transcribe')
        self.assertFalse(seen[0].exists())

    def test_analysis_preserves_suggestions_without_relaxing_keyword(self):
        transcript = {'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '银天的窗边布光。'}]}
        with patch.object(analysis, 'probe', return_value={'durationMs': 60000}), \
             patch.object(analysis, 'extract_audio'), \
             patch.object(analysis, 'transcribe', return_value=transcript):
            result = analysis.analyze(Path('source'), Path('model'), '窗边布光', required_keyword='阴天')
        self.assertEqual(result['candidates'], [])
        self.assertEqual(result['diagnostics']['suggestions'][0]['sentenceId'], 's1')
