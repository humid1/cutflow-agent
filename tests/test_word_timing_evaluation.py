import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location('word_timing_evaluation',
    Path(__file__).resolve().parent / 'evaluation' / 'word_timing.py')
evaluation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluation)


class WordTimingEvaluationTest(unittest.TestCase):
    def test_summary_counts_anomalies_without_returning_text(self):
        word = lambda text, start, end: SimpleNamespace(word=text, start=start, end=end)
        segments = [SimpleNamespace(start=0, end=3, text='甲。乙！', words=[
            word('甲。', 0, 1), word('乙！', .8, .8), word('额外', 2, 4)]),
            SimpleNamespace(start=4, end=5, text='无词。', words=None),
            SimpleNamespace(start=5, end=6, text='异常', words=[word('异常', float('nan'), 6)])]
        result = evaluation.summarize(segments)
        self.assertEqual(result, {'segments': 3, 'segments_with_words': 2, 'segments_without_words': 1,
            'segments_with_multiple_sentence_marks': 1, 'words': 4, 'nonfinite_word_times': 1,
            'nonpositive_word_durations': 1, 'zero_word_durations': 1, 'negative_word_durations': 0,
            'overlapping_words': 1, 'words_outside_segment': 1,
            'word_text_mismatched_segments': 1, 'segments_with_invalid_word_times': 2,
            'segments_with_unreliable_words': 2})
        self.assertNotIn('甲', str(result))

    def test_overlap_compares_against_all_earlier_ends(self):
        word = lambda text, start, end: SimpleNamespace(word=text, start=start, end=end)
        segment = SimpleNamespace(start=0, end=10, text='甲乙丙', words=[
            word('甲', 0, 10), word('乙', 1, 2), word('丙', 3, 4)])
        result = evaluation.summarize([segment])
        self.assertEqual(result['overlapping_words'], 2)
        self.assertEqual(result['segments_with_invalid_word_times'], 1)


if __name__ == '__main__':
    unittest.main()
