import importlib.util
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packages/planner'))
from planner import Sentence
from edit import EditError, build_edit


class EditTest(unittest.TestCase):
    def setUp(self):
        self.sentences = [Sentence('s1', 10000, 30000, '阴天适合窗边布光。'),
                          Sentence('s2', 30000, 55000, '让侧光照进来。')]
        self.cues = [{'id': 'c1', 'startMs': 9000, 'endMs': 11000, 'text': '阴天'},
                     {'id': 'c2', 'startMs': 30000, 'endMs': 32000, 'text': '测光'}]

    def test_original_evidence_and_projection(self):
        edit = build_edit(self.sentences, self.cues, 60000, 's1', 's2', '阴天',
                          [{'cueId': 'c2', 'text': '侧光'}], 'contain')
        self.assertEqual(edit['source']['inMs'], 10000)
        self.assertEqual(edit['captions'][0]['startMs'], 0)
        self.assertEqual(edit['captions'][0]['endMs'], 1000)
        self.assertEqual(edit['captions'][1]['startMs'], 20000)
        self.assertEqual(edit['captions'][1]['text'], '侧光')
        self.assertEqual(self.cues[1]['text'], '测光')

    def test_keyword_cannot_be_invented_by_caption_override(self):
        with self.assertRaises(EditError) as exc:
            build_edit(self.sentences, self.cues, 60000, 's2', 's2', '阴天',
                       [{'cueId': 'c2', 'text': '阴天'}], 'contain')
        self.assertEqual(exc.exception.code, 'KEYWORD_MISSING')

    def test_selected_caption_must_be_renderable_but_can_be_corrected(self):
        cues = [{'id': 'c1', 'startMs': 10000, 'endMs': 30000, 'text': '长' * 101},
                {'id': 'c2', 'startMs': 30000, 'endMs': 32000, 'text': '正常'}]
        with self.assertRaises(EditError) as exc:
            build_edit(self.sentences, cues, 60000, 's1', 's2', '', [], 'contain')
        self.assertEqual(exc.exception.code, 'INVALID_CAPTION')
        edit = build_edit(self.sentences, cues, 60000, 's1', 's2', '', [{'cueId': 'c1', 'text': '已修改'}], 'contain')
        self.assertEqual(edit['captions'][0]['text'], '已修改')
        build_edit(self.sentences, cues, 60000, 's2', 's2', '', [], 'contain')
        cues[0]['text'] = '有\n换行'
        with self.assertRaises(EditError):
            build_edit(self.sentences, cues, 60000, 's1', 's2', '', [], 'contain')
        cues[0]['text'] = '有\x00空字符'
        with self.assertRaises(EditError):
            build_edit(self.sentences, cues, 60000, 's1', 's2', '', [], 'contain')
        cues[0] = {'id': 'c1', 'startMs': 9999, 'endMs': 10001, 'text': '太短'}
        with self.assertRaises(EditError):
            build_edit(self.sentences, cues, 60000, 's1', 's2', '', [], 'contain')

    def test_rejects_removed_overrides_and_reverse_range(self):
        with self.assertRaises(EditError) as exc:
            build_edit(self.sentences, self.cues, 60000, 's2', 's2', '',
                       [{'cueId': 'c1', 'text': '校正'}], 'cover')
        self.assertEqual(exc.exception.code, 'OVERRIDE_OUTSIDE_RANGE')
        with self.assertRaises(EditError):
            build_edit(self.sentences, self.cues, 60000, 's2', 's1', '', [], 'contain')

    def test_range_duration_boundaries_and_unknown_sentence(self):
        for length, accepted in [(19999, False), (20000, True), (75000, True), (75001, False)]:
            with self.subTest(length=length):
                sentences = [Sentence('s1', 0, length, '测试原文')]
                if accepted:
                    edit = build_edit(sentences, [], length, 's1', 's1', '', [], 'contain')
                    self.assertEqual(edit['source']['outMs'], length)
                else:
                    with self.assertRaises(EditError) as exc:
                        build_edit(sentences, [], length, 's1', 's1', '', [], 'contain')
                    self.assertEqual(exc.exception.code, 'INVALID_DURATION')
        with self.assertRaises(EditError) as exc:
            build_edit(self.sentences, self.cues, 60000, 'missing', 's2', '', [], 'contain')
        self.assertEqual(exc.exception.code, 'INVALID_RANGE')
        with self.assertRaises(EditError) as exc:
            build_edit(self.sentences, self.cues, 54000, 's1', 's2', '', [], 'contain')
        self.assertEqual(exc.exception.code, 'INVALID_TRANSCRIPT')
