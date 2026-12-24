import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

EVALUATION = Path(__file__).parent / 'evaluation'
sys.path.insert(0, str(EVALUATION))
import blind_eval  # noqa: E402


def good_rating(**overrides):
    base = {'onTopic': True, 'complete': True, 'faithful': True, 'usable': True, 'reversal': False}
    base.update(overrides)
    return base


def make_sample(index: int, topics_kw: str = '阴天') -> dict:
    # 40s sample with 2 sentences and a reference interval.
    sents = [
        {'id': f's1', 'startMs': 0, 'endMs': 20000, 'text': f'第{index}段{topics_kw}布光要点。'},
        {'id': f's2', 'startMs': 20000, 'endMs': 40000, 'text': '第二个要点是把侧光压低。'},
    ]
    return {
        'id': f'sample-{index:02d}', 'topic': '布光', 'targetSec': 45, 'requiredKeyword': topics_kw,
        'sentences': sents, 'reference': {'inMs': 0, 'outMs': 40000},
        'arms': {
            'rules': [{'firstSentenceId': 's1', 'lastSentenceId': 's2', 'inMs': 0, 'outMs': 40000}],
            'vector': [{'firstSentenceId': 's2', 'lastSentenceId': 's2', 'inMs': 20000, 'outMs': 40000}],
        },
    }


def build_fixture(root: Path, count: int = 20):
    manifest = root / 'manifest.json'
    manifest.write_text(json.dumps({'samples': [make_sample(i) for i in range(count)]}, ensure_ascii=False),
                        encoding='utf-8')
    out = root / 'blind'
    info = blind_eval.create_packets(manifest, out, raters=['alice', 'bob'], seed=42)
    return manifest, Path(info['keyFile']), out


class BlindEvalTest(unittest.TestCase):
    def test_pack_hides_arm_names_and_shuffles_per_rater(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / 'm.json'
            out = root / 'blind'
            manifest.write_text(json.dumps({'samples': [make_sample(i) for i in range(3)]}, ensure_ascii=False), encoding='utf-8')
            info = blind_eval.create_packets(manifest, out, raters=['alice', 'bob'], seed=7, min_samples=1)
            a_text = Path(info['raterSheets'][0]).read_text(encoding='utf-8')
            self.assertNotIn('rules', a_text)
            self.assertNotIn('vector', a_text)
            sheet_a = json.loads(a_text)
            sheet_b = json.loads(Path(info['raterSheets'][1]).read_text(encoding='utf-8'))
            order_a = [it['blindId'] for it in sheet_a['items']]
            order_b = [it['blindId'] for it in sheet_b['items']]
            self.assertNotEqual(order_a, order_b)
            key = json.loads(Path(info['keyFile']).read_text(encoding='utf-8'))
            self.assertEqual(len(key['blinding']), 6)

    def test_official_requires_20_samples_two_raters_and_adjudication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest, key_path, out = build_fixture(root, count=20)
            # Official mode refuses <20 samples.
            m_small = root / 'small.json'
            m_small.write_text(json.dumps({'samples': [make_sample(1)]}, ensure_ascii=False), encoding='utf-8')
            with self.assertRaises(ValueError):
                blind_eval.read_manifest(m_small, min_samples=blind_eval.OFFICIAL_SAMPLE_COUNT)

            # Same sheet twice with same raterId rejected.
            sheet_a = json.loads((out / 'rater_alice.json').read_text(encoding='utf-8'))
            duplicate = root / 'dup.json'
            duplicate.write_text(json.dumps(sheet_a), encoding='utf-8')
            with self.assertRaises(ValueError):
                blind_eval.score_sheets(manifest, key_path, [out / 'rater_alice.json', duplicate])

            # Build complete, non-overlapping ratings for two raters.
            scores_a, scores_b = {}, {}
            for blind_id, meta in json.loads(key_path.read_text(encoding='utf-8'))['blinding'].items():
                n = 1
                scores_a[blind_id] = [good_rating() for _ in range(n)]
                # Vector arm: rater B judges item 0 unusable on first 10 samples -> disagreements.
                idx = int(meta['sampleId'].split('-')[1])
                if meta['arm'] == 'vector' and 1 <= idx <= 10:
                    scores_b[blind_id] = [good_rating(usable=False)]
                else:
                    scores_b[blind_id] = [good_rating() for _ in range(n)]
            pa, pb = root / 'a.json', root / 'b.json'
            pa.write_text(json.dumps({'raterId': 'alice', 'scores': scores_a}), encoding='utf-8')
            pb.write_text(json.dumps({'raterId': 'bob', 'scores': scores_b}), encoding='utf-8')
            partial = blind_eval.score_sheets(manifest, key_path, [pa, pb])
            self.assertFalse(partial['complete'])
            self.assertEqual(partial['disagreementCount'], 10)
            self.assertEqual(partial['unresolvedDisagreements'], 10)

            # Adjudicator rules half in favor of usable -> vector rate 15/20 < 16/20.
            adjudication = {}
            for k in partial['unresolvedKeys'][:5]:
                adjudication[k] = good_rating(usable=False)
            for k in partial['unresolvedKeys'][5:]:
                adjudication[k] = good_rating()
            padj = root / 'adj.json'
            padj.write_text(json.dumps(adjudication), encoding='utf-8')
            done = blind_eval.score_sheets(manifest, key_path, [pa, pb], padj)
            self.assertTrue(done['complete'])
            self.assertEqual(done['unresolvedDisagreements'], 0)
            self.assertAlmostEqual(done['arms']['vector']['selectionUsabilityRate'], 15 / 20)
            self.assertFalse(done['arms']['vector']['meetsTargets'])
            self.assertTrue(done['arms']['rules']['meetsTargets'])

            # Severe reversal=1 on one rules candidate -> fails reversal target even at 20/20 usability.
            adj2 = json.loads(padj.read_text(encoding='utf-8'))
            rules_bid = next(bid for bid, m in json.loads(key_path.read_text(encoding='utf-8'))['blinding'].items()
                             if m['arm'] == 'rules' and m['sampleId'] == 'sample-00')
            scores_a[rules_bid] = [good_rating(reversal=True)]
            pa.write_text(json.dumps({'raterId': 'alice', 'scores': scores_a}), encoding='utf-8')
            adj2[f'{rules_bid}:0'] = good_rating(reversal=True)
            padj.write_text(json.dumps(adj2), encoding='utf-8')
            reversed_run = blind_eval.score_sheets(manifest, key_path, [pa, pb], padj)
            self.assertEqual(reversed_run['arms']['rules']['severeReversals'], 1)
            self.assertFalse(reversed_run['arms']['rules']['meetsTargets'])

    def test_cli_check_and_missing_scores_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / 'm.json'
            manifest.write_text(json.dumps({'samples': [make_sample(i) for i in range(20)]}), encoding='utf-8')
            proc = subprocess.run([sys.executable, str(EVALUATION / 'blind_eval.py'), 'check', '--manifest', str(manifest)],
                                  capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(json.loads(proc.stdout)['officialSampleCount'])


if __name__ == '__main__':
    unittest.main()
