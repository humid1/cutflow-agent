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

    def test_similar_keyword_is_a_pointer_not_candidate_evidence(self):
        sentences = [planner.Sentence('s1', 0, 20000, '银天的窗边布光很柔和。'),
                     planner.Sentence('s2', 20000, 45000, '最后检查鼻影。')]
        self.assertEqual(planner.select(sentences, '窗边布光', 45, '阴天'), [])
        info = planner.diagnose_empty(sentences, '窗边布光', '阴天')
        self.assertEqual(info['code'], 'KEYWORD_NOT_FOUND')
        self.assertEqual([item['sentenceId'] for item in info['suggestions']], ['s1'])
        self.assertEqual(info['suggestions'][0]['text'], sentences[0].text)

    def test_diagnostics_limits_and_reason_codes(self):
        self.assertEqual(planner.diagnose_empty(self.sentences, '不存在', '')['code'], 'TOPIC_NOT_FOUND')
        self.assertEqual(planner.diagnose_empty(self.sentences, '窗边布光', '阴天')['code'], 'NO_MATCHING_WINDOW')
        self.assertEqual(planner.diagnose_empty(self.sentences, '窗边布光', '晴')['suggestions'], [])
        long_text = [planner.Sentence('long', 0, 45000, '无' * 50001)]
        self.assertTrue(planner.diagnose_empty(long_text, '目标', '阴天')['scanTruncated'])
        suggestions = [planner.Sentence(str(i), i * 1000, (i + 1) * 1000, '银天') for i in range(5)]
        self.assertEqual(len(planner.diagnose_empty(suggestions, '目标', '阴天')['suggestions']), 3)

    def test_fullwidth_normalization_and_time_validation(self):
        self.assertEqual(planner.normalize(' Ａ １ '), 'a1')
        with self.assertRaises(ValueError):
            planner.select([self.sentences[1], self.sentences[0]], '窗边布光')

    def test_evidence_deduplicates_topic_and_keyword_in_source_order(self):
        sentences = [planner.Sentence('a', 0, 15000, '阴天的窗边。'),
                     planner.Sentence('b', 15000, 30000, '阴天。'),
                     planner.Sentence('c', 30000, 45000, '窗边。')]
        result = planner.select(sentences, '窗边', 45, '阴天')
        self.assertEqual(result[0]['evidenceSentenceIds'], ['a', 'b', 'c'])
        self.assertEqual((result[0]['inMs'], result[0]['outMs']), (0, 45000))

    def test_cross_boundary_unicode_composition_does_not_invent_evidence(self):
        sentences = [planner.Sentence('a', 0, 10000, 'e'),
                     planner.Sentence('b', 10000, 20000, '\u0301')]
        self.assertEqual(planner.select(sentences, 'e'), [])

    def test_partial_topic_clues_are_grounded_and_keyword_remains_strict(self):
        sentences = [planner.Sentence('s1', 0, 20000, '阴天在窗边的拍摄。'),
                     planner.Sentence('s2', 20000, 45000, '然后调整布光。')]
        result = planner.select(sentences, '窗边布光', 45, '阴天')
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['matchedTopicClues'], ['窗边', '布光'])
        self.assertEqual(result[0]['evidenceSentenceIds'], ['s1', 's2'])
        self.assertIn('仅匹配部分主题线索', result[0]['warnings'][0])
        self.assertIn('包含必含原话', result[0]['reason'])
        self.assertEqual(planner.select(sentences, '窗边布光', 45, '晴天'), [])

    def test_insufficient_or_scattered_clues_do_not_make_a_candidate(self):
        sparse = [planner.Sentence('s1', 0, 45000, '窗边有一张桌子。')]
        self.assertEqual(planner.select(sparse, '窗边布光'), [])
        scattered = [planner.Sentence('s1', 0, 25000, '窗边的场景。'),
                     planner.Sentence('s2', 100000, 125000, '调整布光。')]
        self.assertEqual(planner.select(scattered, '窗边布光'), [])
        self.assertEqual(planner.diagnose_empty(scattered, '窗边布光')['code'], 'NO_MATCHING_WINDOW')

    def test_full_topic_match_ranks_above_partial_with_same_timing(self):
        sentences = [planner.Sentence('s1', 0, 45000, '窗边的布光。'),
                     planner.Sentence('s2', 50000, 95000, '窗边布光。')]
        result = planner.select(sentences, '窗边布光')
        self.assertEqual([item['firstSentenceId'] for item in result], ['s2', 's1'])
        self.assertNotIn('matchedTopicClues', result[0])
        self.assertIn('matchedTopicClues', result[1])

    def test_single_character_and_unrelated_topics_remain_literal(self):
        sentences = [planner.Sentence('s1', 0, 45000, '这段讲人物。')]
        self.assertEqual(planner.select(sentences, '光'), [])
        self.assertEqual(planner.select(sentences, '窗边布光'), [])

    def test_model_may_only_reorder_validated_windows(self):
        sentences = [planner.Sentence('s1', 0, 45000, '阴天的窗边。'),
                     planner.Sentence('s2', 50000, 95000, '阴天的窗边。')]
        rules = planner.select(sentences, '窗边', 45, '阴天')
        observed = []
        def reverse(request):
            observed.append(request)
            return [window['id'] for window in reversed(request['windows'])]
        ranking = {}
        result = planner.select(sentences, '窗边', 45, '阴天', reorder=reverse, ranking_info=ranking)
        self.assertEqual(ranking['mode'], 'model')
        self.assertEqual([item['firstSentenceId'] for item in result], ['s2', 's1'])
        self.assertEqual(result, list(reversed(rules)))
        self.assertEqual([window['id'] for window in observed[0]['windows']], ['w0', 'w1'])
        self.assertEqual(observed[0]['windows'][0]['after']['id'], 's2')

    def test_invalid_model_order_falls_back_without_inventing_windows(self):
        sentences = [planner.Sentence('s1', 0, 45000, '窗边。'),
                     planner.Sentence('s2', 50000, 95000, '窗边。')]
        rules = planner.select(sentences, '窗边')
        for order in (['w0', 'w0'], ['w0', 'w999'], ['w0'], None, ['w0', {'id': 'w1'}]):
            ranking = {}
            self.assertEqual(planner.select(sentences, '窗边', reorder=lambda _: order, ranking_info=ranking), rules)
            self.assertEqual(ranking['mode'], 'rules_fallback')

    def test_model_pool_is_diverse_and_invalid_response_preserves_rules(self):
        sentences = [planner.Sentence(str(i), i * 5000, (i + 1) * 5000, '窗边。') for i in range(15)]
        rules = planner.select(sentences, '窗边')
        observed = []
        def capture(request):
            observed.extend(request['windows'])
            return None
        ranking = {}
        self.assertEqual(planner.select(sentences, '窗边', reorder=capture, ranking_info=ranking), rules)
        self.assertEqual(ranking['mode'], 'rules_fallback')
        self.assertGreater(len(observed), 1)
        self.assertLessEqual(len(observed), 8)
        by_id = {sentence.id: sentence for sentence in sentences}
        spans = [(by_id[window['sentences'][0]['id']].start_ms,
                  by_id[window['sentences'][-1]['id']].end_ms) for window in observed]
        for index, (start, end) in enumerate(spans):
            for other_start, other_end in spans[:index]:
                self.assertLessEqual(planner._window_overlap(start, end, other_start, other_end), .60)

    def test_single_distinct_window_does_not_invoke_model(self):
        sentences = [planner.Sentence('a', 0, 10000, '窗边。'),
                     planner.Sentence('b', 10000, 45000, '窗边。')]
        ranking = {}
        result = planner.select(sentences, '窗边', reorder=lambda _: self.fail('model invoked'), ranking_info=ranking)
        self.assertEqual(result, planner.select(sentences, '窗边'))
        self.assertEqual(ranking['mode'], 'rules')

    def test_model_never_sees_candidates_without_required_keyword(self):
        sentences = [planner.Sentence('s1', 0, 45000, '窗边。'),
                     planner.Sentence('s2', 50000, 95000, '窗边。')]
        self.assertEqual(planner.select(sentences, '窗边', required_keyword='阴天',
                                        reorder=lambda _: self.fail('model invoked')), [])


if __name__ == '__main__':
    unittest.main()
