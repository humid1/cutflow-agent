import importlib.util
import sys
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('planner', Path(__file__).resolve().parents[1] / 'packages/planner/planner.py')
planner = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = planner
spec.loader.exec_module(planner)


class PlannerTest(unittest.TestCase):
    def setUp(self):
        self.sentences = [planner.Sentence('s1', 0, 15000, '阴天的窗边布光很柔和。'),
                          planner.Sentence('s2', 15500, 30000, '让侧光照进来。'),
                          planner.Sentence('s3', 30500, 45000, '最后检查鼻影。')]

    def test_candidate_contains_original_evidence(self):
        result = planner.select(self.sentences, '窗边布光', 45, '阴天')
        self.assertEqual(len(result), 1)
        self.assertEqual((result[0]['inMs'], result[0]['outMs']), (0, 45000))
        self.assertEqual(result[0]['evidenceSentenceIds'], ['s1'])

    def test_missing_keyword_does_not_make_up_a_result(self):
        self.assertEqual(planner.select(self.sentences, '窗边布光', 45, '晴天'), [])

    def test_fullwidth_normalization_and_time_validation(self):
        self.assertEqual(planner.normalize(' Ａ １ '), 'a1')
        with self.assertRaises(ValueError):
            planner.select([self.sentences[1], self.sentences[0]], '窗边布光')

    def test_evidence_deduplicates_topic_and_keyword_in_source_order(self):
        sentences = [planner.Sentence('a', 0, 15000, '阴天的窗边。'),
                     planner.Sentence('b', 15000, 30000, '阴天。'),
                     planner.Sentence('c', 30000, 45000, '窗边。')]
        result = planner.select(sentences, '窗边', 45, '阴天')
        self.assertEqual(result[0]['evidenceSentenceIds'], ['a', 'c', 'b'])
        self.assertEqual((result[0]['inMs'], result[0]['outMs']), (0, 45000))

    def test_cross_boundary_unicode_composition_does_not_invent_evidence(self):
        sentences = [planner.Sentence('a', 0, 10000, 'e'),
                     planner.Sentence('b', 10000, 20000, '\u0301')]
        self.assertEqual(planner.select(sentences, 'e'), [])


if __name__ == '__main__':
    unittest.main()
