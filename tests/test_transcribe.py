import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location('transcribe', Path(__file__).resolve().parents[1] / 'workers/media/transcribe.py')
transcribe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(transcribe)


class TranscriptTest(unittest.TestCase):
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
