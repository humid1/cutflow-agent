import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('cer', Path(__file__).parent / 'evaluation' / 'cer.py')
cer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cer)


class CharacterErrorRateTest(unittest.TestCase):
    def test_substitution_deletion_and_insertion(self):
        result = cer.calculate('窗边光线', '窗前光线啊')
        self.assertEqual((result['substitutions'], result['deletions'], result['insertions']), (1, 0, 1))
        self.assertEqual(result['cer'], 0.5)
        self.assertEqual(cer.calculate('窗边光线', '窗边')['deletions'], 2)

    def test_normalization_and_empty_reference(self):
        self.assertEqual(cer.calculate('Ａ，B 12！', 'ab12')['cer'], 0)
        self.assertEqual(cer.calculate('台', '臺')['cer'], 1)
        self.assertEqual(cer.calculate('一', '一二三')['cer'], 2)
        with self.assertRaises(ValueError):
            cer.calculate('，！ ', '内容')

    def test_analysis_json_and_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'analysis.json'
            path.write_text(json.dumps({'transcript': {'sentences': [{'text': '窗边'}, {'text': '布光'}]}}, ensure_ascii=False), encoding='utf-8')
            self.assertEqual(cer.analysis_text(path), '窗边布光')
            path.write_text('{"transcript":{"sentences":[{}]}}', encoding='utf-8')
            with self.assertRaises(ValueError):
                cer.analysis_text(path)
        with self.assertRaisesRegex(ValueError, 'too large'):
            cer.calculate('字' * 2300, '词' * 2300)


if __name__ == '__main__':
    unittest.main()
