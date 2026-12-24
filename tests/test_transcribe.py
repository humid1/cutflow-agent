import importlib.util
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'workers/media'))

spec = importlib.util.spec_from_file_location('transcribe', Path(__file__).resolve().parents[1] / 'workers/media/transcribe.py')
transcribe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(transcribe)


class TranscriptTest(unittest.TestCase):
    def test_hotwords_sanitized_and_not_combined_with_initial_prompt(self):
        self.assertEqual(transcribe.normalize_hotwords('桃園市, 中正路 <script> 窗边布光！\n夜景'), '桃園市 中正路 script 窗边布光 夜景')
        self.assertEqual(transcribe.normalize_hotwords('  '), '')
        self.assertEqual(transcribe.normalize_hotwords(None), '')
        self.assertLessEqual(len(transcribe.normalize_hotwords('词' * 500)), transcribe.MAX_HOTWORD_CHARS)

        calls = []
        class FakeModel:
            def __init__(self, *args, **kwargs):
                pass
            def transcribe(self, path, **kwargs):
                calls.append(kwargs)
                if kwargs.get('hotwords'):
                    # Simulate hallucination loop from hotwords.
                    return iter([SimpleNamespace(start=0, end=9, text='窗' * 20)]), SimpleNamespace(language='zh')
                return iter([SimpleNamespace(start=0, end=9, text='窗边布光。')]), SimpleNamespace(language='zh')

        with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, {'faster_whisper': SimpleNamespace(WhisperModel=FakeModel)}):
            result = transcribe.transcribe(Path(folder) / 'a.wav', 10000, Path(folder), hotwords='窗边布光')
        self.assertTrue(result['hotwordsFallback'])
        self.assertEqual(result['sentences'][0]['text'], '窗边布光。')
        self.assertEqual(calls[0].get('hotwords'), '窗边布光')
        self.assertNotIn('initial_prompt', calls[0])
        self.assertEqual(calls[1], {'language': 'zh', 'vad_filter': True})

    def test_hotwords_fallback_on_timestamp_error_and_respects_cancel(self):
        calls = []
        class FakeModel:
            def __init__(self, *args, **kwargs):
                pass
            def transcribe(self, path, **kwargs):
                calls.append(kwargs)
                if kwargs.get('hotwords'):
                    # Out-of-order segment timestamps rejected by validator -> fallback.
                    return iter([SimpleNamespace(start=5, end=6, text='后'), SimpleNamespace(start=1, end=2, text='前')]), SimpleNamespace(language='zh')
                return iter([SimpleNamespace(start=0, end=2, text='前'), SimpleNamespace(start=5, end=6, text='后')]), SimpleNamespace(language='zh')

        with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, {'faster_whisper': SimpleNamespace(WhisperModel=FakeModel)}):
            result = transcribe.transcribe(Path(folder) / 'a.wav', 10000, Path(folder), hotwords='必含词')
            self.assertTrue(result.get('hotwordsFallback'))
            self.assertEqual(len(calls), 2)

            # NoSpeechDetected from hotword run is not retried without hotwords (silence stays silence).
            class SilentModel(FakeModel):
                def transcribe(self, path, **kwargs):
                    return iter([]), SimpleNamespace(language='zh')
            with patch.dict(sys.modules, {'faster_whisper': SimpleNamespace(WhisperModel=SilentModel)}):
                with self.assertRaises(transcribe.NoSpeechDetected):
                    transcribe.transcribe(Path(folder) / 'a.wav', 10000, Path(folder), hotwords='必含词')

            # Cancellation raised inside model transcription is never swallowed by hotword fallback.
            class CancelModel(FakeModel):
                def transcribe(self, path, **kwargs):
                    raise RuntimeError('lease lost')
            with patch.dict(sys.modules, {'faster_whisper': SimpleNamespace(WhisperModel=CancelModel)}):
                with self.assertRaisesRegex(RuntimeError, 'cancelled'):
                    transcribe.transcribe(Path(folder) / 'a.wav', 10000, Path(folder), hotwords='词', check_cancel=lambda: (_ for _ in ()).throw(RuntimeError('cancelled')))

        attempts = []
        def spy_run(*args, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError('decoder error')
            return {'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 1000, 'text': 'ok'}]}
        with tempfile.TemporaryDirectory() as folder, patch.object(transcribe, '_run_once', side_effect=spy_run):
            res = transcribe.transcribe(Path(folder) / 'a.wav', 10000, Path(folder), hotwords='词')
        self.assertEqual(res['sentences'][0]['text'], 'ok')
        self.assertTrue(res['hotwordsFallback'])

    def test_hotwords_are_passed_in_child_process_command(self):
        seen = []
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            audio = root / 'speech.wav'
            audio.write_bytes(b'audio')
            output = root / 'out.json'
            def fake_run(cmd, **kwargs):
                seen.append(cmd)
                Path(cmd[5]).write_text('{"sentences":[{"id":"s1","startMs":0,"endMs":900,"text":"桃園市"}]}', encoding='utf-8')
                return subprocess.CompletedProcess(cmd, 0)
            with patch.object(transcribe, 'run_cancellable', side_effect=fake_run):
                result = transcribe.transcribe(audio, 1000, root, check_cancel=lambda: None, hotwords='桃園市')
            self.assertTrue(result['hotwordsApplied'])
            self.assertIn('--hotwords', seen[0])
            self.assertIn('桃園市', seen[0])

    def test_preserves_source_clock_and_skips_empty_segments(self):
        segments = [SimpleNamespace(start=3.5, end=5.2, text=' 窗边布光。 '),
                    SimpleNamespace(start=5.2, end=5.3, text=' '),
                    SimpleNamespace(start=7, end=8, text='阴天。')]
        self.assertEqual(transcribe.transcript_from_segments(segments, 10000)['sentences'], [
            {'id': 's1', 'startMs': 3500, 'endMs': 5200, 'text': '窗边布光。'},
            {'id': 's2', 'startMs': 7000, 'endMs': 8000, 'text': '阴天。'}])

    def test_rejects_overlapping_out_of_bounds_and_silence(self):
        s = SimpleNamespace
        invalid = [[s(start=2, end=4, text='一'), s(start=3, end=5, text='二')],
                   [s(start=0, end=11, text='越界')],
                   [s(start=float('nan'), end=1, text='错误')],
                   [s(start=0, end=1, text=' ')]]
        for segments in invalid:
            with self.subTest(segments=segments), self.assertRaises(ValueError):
                transcribe.transcript_from_segments(segments, 10000)

    def test_clamps_small_end_overrun_without_accepting_a_new_out_of_range_segment(self):
        s = SimpleNamespace
        result = transcribe.transcript_from_segments([s(start=9, end=10.32, text='结尾')], 10000)
        self.assertEqual(result['sentences'][0]['endMs'], 10000)
        with self.assertRaises(ValueError):
            transcribe.transcript_from_segments([s(start=9, end=10.32, text='结尾'),
                                                s(start=10.01, end=10.2, text='片外')], 10000)

    def test_missing_model_is_rejected_before_import(self):
        with self.assertRaises(ValueError):
            transcribe.transcribe(Path('input.mp4'), 10000, Path('missing-model'))

    def test_child_no_speech_is_distinct_from_other_process_failures(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            audio = root / 'speech.wav'
            audio.write_bytes(b'audio')
            with patch.object(transcribe, 'run_cancellable', side_effect=subprocess.CalledProcessError(42, 'test')):
                with self.assertRaises(transcribe.NoSpeechDetected):
                    transcribe.transcribe(audio, 1000, root, check_cancel=lambda: None)
            with patch.object(transcribe, 'run_cancellable', side_effect=subprocess.CalledProcessError(1, 'test')):
                with self.assertRaises(subprocess.CalledProcessError):
                    transcribe.transcribe(audio, 1000, root, check_cancel=lambda: None)

    def test_existing_transcript_output_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            audio = root / 'speech.wav'
            audio.write_bytes(b'audio')
            output = root / 'transcript.json'
            output.write_text('keep')
            with self.assertRaisesRegex(ValueError, 'output path'):
                transcribe.transcribe(audio, 1000, root, check_cancel=lambda: None, result_path=output)
            self.assertEqual(output.read_text(), 'keep')

    def test_cancel_checked_before_requesting_next_segment(self):
        fetched = []
        def segments():
            fetched.append(1)
            yield SimpleNamespace(start=0, end=1, text='第一句')
            fetched.append(2)
            yield SimpleNamespace(start=1, end=2, text='第二句')
        def check():
            if fetched:
                raise RuntimeError('cancelled')
        with self.assertRaisesRegex(RuntimeError, 'cancelled'):
            transcribe.transcript_from_segments(segments(), 3000, check_cancel=check)
        self.assertEqual(fetched, [1])

    def test_cancel_interrupts_model_initialization_and_cleans_working_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            model = root / 'model'
            model.mkdir()
            audio = root / 'speech.wav'
            audio.write_bytes(b'audio')
            marker = root / 'ready'
            (root / 'faster_whisper.py').write_text(
                'import os, pathlib, time\n'
                'class WhisperModel:\n'
                '    def __init__(self, *args, **kwargs):\n'
                '        pathlib.Path(os.environ["CUTFLOW_TEST_READY"]).touch()\n'
                '        time.sleep(30)\n', encoding='utf-8')
            cancelled = threading.Event()
            failures = []
            def check():
                if cancelled.is_set():
                    raise RuntimeError('cancelled')
            def run():
                try:
                    transcribe.transcribe(audio, 60000, model, check_cancel=check)
                except Exception as exc:
                    failures.append(exc)
            with patch.dict(os.environ, {'PYTHONPATH': str(root), 'CUTFLOW_TEST_READY': str(marker)}):
                thread = threading.Thread(target=run)
                thread.start()
                deadline = time.monotonic() + 8
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                try:
                    self.assertTrue(marker.exists())
                finally:
                    cancelled.set()
                    thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0], RuntimeError)
            self.assertEqual(list(root.glob('cutflow-transcript-*')), [])
