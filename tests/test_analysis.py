import importlib.util
import subprocess
import sys
import tempfile
import threading
import time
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
            def fake_transcribe(path, duration, model, device, hotwords=''):
                self.assertTrue(path.is_file())
                self.assertGreaterEqual(duration, 60000)
                seen.append(path)
                return {'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000,
                                       'text': '阴天的窗边布光很柔和。'}]}
            stages = []
            with patch.object(analysis, 'transcribe', side_effect=fake_transcribe):
                result = analysis.analyze(source, Path(tmp), '窗边布光', required_keyword='阴天', on_stage=stages.append)
            self.assertEqual(result['candidates'][0]['evidenceSentenceIds'], ['s1'])
            self.assertEqual(result['warnings'], [])
            self.assertEqual(stages, ['probe', 'extract_audio', 'transcribe', 'select'])
            self.assertFalse(seen[0].exists())

    def test_repetition_warning_preserves_the_transcript(self):
        original = '长城，' * 12
        transcript = {'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': original}]}
        with patch.object(analysis, 'probe', return_value={'durationMs': 60000}), \
             patch.object(analysis, 'extract_audio'), \
             patch.object(analysis, 'transcribe', return_value=transcript):
            result = analysis.analyze(Path('source'), Path('model'), '长城', required_keyword='长城')
        self.assertEqual(result['warnings'], ['repeated_transcript'])
        self.assertEqual(result['transcript']['sentences'][0]['text'], original)
        self.assertTrue(result['candidates'])

    def test_short_repetition_does_not_trigger_warning(self):
        self.assertEqual(analysis.transcript_warnings([{'text': '哈哈，好好说，看看窗边。'}]), [])

    def test_repetition_warning_detects_repetition_across_sentences(self):
        sentences = [{'text': text} for text in ('长', '城') * 8]
        self.assertEqual(analysis.transcript_warnings(sentences), ['repeated_transcript'])

    def test_repetition_warning_ignores_seven_repetitions(self):
        self.assertEqual(analysis.transcript_warnings([{'text': '测试' * 7}]), [])

    def test_repetition_warning_ignores_unrelated_sentences(self):
        sentences = [{'text': text} for text in ('今天天气很好。', '我们去公园散步。', '明天还要上班。')]
        self.assertEqual(analysis.transcript_warnings(sentences), [])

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

    def test_analysis_reports_validated_reranking(self):
        transcript = {'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天窗边。'},
                                    {'id': 's2', 'startMs': 50000, 'endMs': 95000, 'text': '阴天窗边。'}]}
        with patch.object(analysis, 'probe', return_value={'durationMs': 100000}), \
             patch.object(analysis, 'extract_audio'), \
             patch.object(analysis, 'transcribe', return_value=transcript):
            result = analysis.analyze(Path('source'), Path('model'), '窗边', required_keyword='阴天',
                                      reorder=lambda request: [item['id'] for item in reversed(request['windows'])])
        self.assertEqual(result['ranking']['mode'], 'model')
        self.assertEqual([item['firstSentenceId'] for item in result['candidates']], ['s2', 's1'])
        self.assertTrue(all(item['evidenceSentenceIds'] for item in result['candidates']))

    def test_cancel_during_audio_extraction_stops_child_and_removes_intermediate(self):
        import extract_audio as audio_module
        from cancellable_process import run_cancellable
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ready = root / 'ready'
            cancelled = threading.Event()
            failures = []
            audio_paths = []
            def check():
                if cancelled.is_set():
                    raise RuntimeError('cancelled')
            def run_child(command, **kwargs):
                if command[0] == 'ffprobe':
                    return subprocess.CompletedProcess(command, 0, '{"format":{"start_time":"0"}}', '')
                audio = Path(command[-1])
                audio_paths.append(audio)
                return run_cancellable([sys.executable, '-c',
                    'import pathlib,sys,time; pathlib.Path(sys.argv[1]).write_bytes(b"partial"); '
                    'pathlib.Path(sys.argv[2]).touch(); time.sleep(30)', str(audio), str(ready)], **kwargs)
            def run():
                try:
                    analysis.analyze(root / 'source.mp4', root, '主题', check_cancel=check)
                except Exception as exc:
                    failures.append(exc)
            with patch.object(analysis, 'probe', return_value={'durationMs': 60000}), \
                 patch.object(audio_module, 'run_cancellable', side_effect=run_child), \
                 patch.object(analysis, 'transcribe') as transcribe:
                thread = threading.Thread(target=run)
                thread.start()
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                try:
                    self.assertTrue(ready.exists())
                finally:
                    cancelled.set()
                    thread.join(5)
                transcribe.assert_not_called()
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0], analysis.AnalysisError)
            self.assertEqual(failures[0].stage, 'extract_audio')
            self.assertIsInstance(failures[0].cause, RuntimeError)
            self.assertEqual(len(audio_paths), 1)
            self.assertFalse(audio_paths[0].exists())
