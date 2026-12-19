import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

EVALUATION = Path(__file__).parent / 'evaluation'
sys.path.insert(0, str(EVALUATION))
spec = importlib.util.spec_from_file_location('cer_batch', EVALUATION / 'cer_batch.py')
batch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(batch)


class BatchCharacterErrorRateTest(unittest.TestCase):
    def test_aggregates_counts_and_reports_missing_sample(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'ref1.txt').write_text('一二', encoding='utf-8')
            (root / 'hyp1.txt').write_text('一三', encoding='utf-8')
            (root / 'ref2.txt').write_text('甲乙丙丁', encoding='utf-8')
            (root / 'hyp2.json').write_text(json.dumps({'transcript': {'sentences': [{'text': '甲乙丙戊'}]}}, ensure_ascii=False), encoding='utf-8')
            manifest = root / 'manifest.json'
            manifest.write_text(json.dumps({'samples': [
                {'id': 'one', 'reference': 'ref1.txt', 'hypothesis': 'hyp1.txt'},
                {'id': 'two', 'reference': 'ref2.txt', 'hypothesis': 'hyp2.json', 'hypothesisFormat': 'analysis-json'},
                {'id': 'missing', 'reference': 'absent.txt', 'hypothesis': 'hyp1.txt'},
            ]}), encoding='utf-8')
            report = batch.evaluate(manifest)
            summary = report['summary']
            self.assertEqual((summary['total'], summary['succeeded'], summary['failed']), (3, 2, 1))
            self.assertEqual((summary['referenceCharacters'], summary['errors']), (6, 2))
            self.assertIsNone(summary['cer'])
            self.assertFalse(summary['complete'])
            self.assertAlmostEqual(summary['cerOfSuccessful'], 2 / 6)
            self.assertEqual(report['samples'][2]['status'], 'FAILED')
            self.assertNotIn('甲乙丙丁', json.dumps(report, ensure_ascii=False))
            process = subprocess.run([sys.executable, str(EVALUATION / 'cer_batch.py'), '--manifest', str(manifest)],
                                     capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(process.returncode, 1)
            self.assertEqual(json.loads(process.stdout)['summary']['failed'], 1)
            data = json.loads(manifest.read_text(encoding='utf-8'))
            data['samples'].pop()
            manifest.write_text(json.dumps(data), encoding='utf-8')
            completed = batch.evaluate(manifest)['summary']
            self.assertTrue(completed['complete'])
            self.assertAlmostEqual(completed['cer'], 2 / 6)

    def test_all_fail_and_duplicate_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / 'manifest.json'
            sample = {'id': 'one', 'reference': 'missing', 'hypothesis': 'missing'}
            manifest.write_text(json.dumps({'samples': [sample]}), encoding='utf-8')
            self.assertIsNone(batch.evaluate(manifest)['summary']['cer'])
            manifest.write_text(json.dumps({'samples': [sample, sample]}), encoding='utf-8')
            with self.assertRaises(ValueError):
                batch.evaluate(manifest)


if __name__ == '__main__':
    unittest.main()
