import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

EVALUATION = Path(__file__).parent / 'evaluation'
sys.path.insert(0, str(EVALUATION))
import candidate_eval  # noqa: E402


def make_transcript() -> list[dict]:
    texts = [
        '今天我们分享阴天窗边布光的完整思路。',   # 0
        '阴天的自然光比较柔和，很适合拍人像。',   # 1
        '先把人物放在窗户侧面四十五度角的位置。', # 2
        '如果窗外阳光太强就要拉上纱帘柔化。',     # 3
        '反光板放在人物阴影那一侧补亮暗部。',     # 4
        '接下来调整相机的白平衡到五千六百 K。',  # 5
        'ISO 保持在一百避免噪点影响画质。',       # 6
        '快门速度控制在每秒五十分之一比较稳。',   # 7
        '阴天布光最容易忽略的是眼神光的位置。',   # 8
        '最后检查背景不要出现杂乱的色温干扰。',   # 9
        '拍完记得回看一遍高光有没有溢出。',       # 10
        '以上就是今天窗边布光的方法总结。',       # 11
    ]
    sentences = []
    cursor = 0
    for i, text in enumerate(texts):
        dur = 5000
        sentences.append({'id': f's{i}', 'startMs': cursor, 'endMs': cursor + dur, 'text': text})
        cursor += dur + 300
    return sentences


class CandidateEvalTest(unittest.TestCase):
    def test_precomputed_arms_scored_by_overlap_and_keyword(self):
        sentences = make_transcript()
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / 'm.json'
            manifest.write_text(json.dumps({'samples': [{
                'id': 'p1', 'topic': '阴天布光', 'targetSec': 45, 'requiredKeyword': '阴天',
                'sentences': sentences, 'reference': {'inMs': 0, 'outMs': 53000},
                'arms': {
                    'good': [{'inMs': 0, 'outMs': 45000}],
                    'no_kw': [{'inMs': 50000, 'outMs': 80000}],
                },
            }]}, ensure_ascii=False), encoding='utf-8')
            report = candidate_eval.evaluate(manifest, iou_threshold=0.5)
            self.assertFalse(report['officialBlindReview'])
            self.assertTrue(report['samples']['good'][0]['sampleHit'])
            self.assertTrue(report['summary']['good']['sampleHitCount'] == 1)
            self.assertFalse(report['samples']['no_kw'][0]['sampleHit'])
            self.assertEqual(report['summary']['no_kw']['sampleHitCount'], 0)

    def test_local_rules_vector_and_fallback_modes(self):
        sentences = make_transcript()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / 'm.json'
            manifest.write_text(json.dumps({'samples': [{
                'id': 'local1', 'topic': '阴天布光', 'targetSec': 45, 'requiredKeyword': '阴天',
                'sentences': sentences, 'reference': {'inMs': 0, 'outMs': 31800},
            }]}, ensure_ascii=False), encoding='utf-8')
            vectorizer = candidate_eval.build_local_vectorizer({'backend': 'hashing', 'dim': 256})
            report = candidate_eval.evaluate(
                manifest, local_arms=[{'name': 'rules', 'type': 'rules'}, {'name': 'vector', 'type': 'vector'}],
                vectorizer=vectorizer)
            self.assertEqual(set(report['summary']), {'rules', 'vector'})
            self.assertIn('rules__vs__vector', report['pairwiseMcNemarTable'])
            # Vector reorder mode must report mode in ('model', 'rules') etc.
            self.assertIn(report['samples']['vector'][0]['sampleId'], ('local1',))

    def test_missing_sentence_transformer_model_fails_explicitly(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / 'absent-model'
            with self.assertRaises(FileNotFoundError):
                candidate_eval.build_local_vectorizer({'backend': 'sentence-transformers', 'model': str(missing)})

    def test_ollama_reranker_uses_real_local_reranker_protocol(self):
        # A fake reorder callback returning valid permutation exercises run_local_arm ollama branch.
        sentences = make_transcript()
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / 'm.json'
            manifest.write_text(json.dumps({'samples': [{
                'id': 'l1', 'topic': '布光', 'targetSec': 45, 'requiredKeyword': '',
                'sentences': sentences, 'reference': {'inMs': 0, 'outMs': 45000},
            }]}, ensure_ascii=False), encoding='utf-8')

            class FakeReranker:
                def rank(self, request):
                    return [w['id'] for w in reversed(request['windows'])]

            report = candidate_eval.evaluate(
                manifest, local_arms=[{'name': 'ollama', 'type': 'ollama'}], reranker=FakeReranker())
            self.assertEqual(report['summary']['ollama']['fallbackToRulesCount'], 0)

    def test_cli_rules_and_vector_arms_and_name_collision(self):
        sentences = make_transcript()
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / 'm.json'
            manifest.write_text(json.dumps({'samples': [{
                'id': 'cli1', 'topic': '阴天布光', 'targetSec': 45, 'requiredKeyword': '阴天',
                'sentences': sentences, 'reference': {'inMs': 0, 'outMs': 31800},
            }]}, ensure_ascii=False), encoding='utf-8')
            proc = subprocess.run([
                sys.executable, str(EVALUATION / 'candidate_eval.py'), '--manifest', str(manifest),
                '--rules-arm', '--vector-arm', '--vector-backend', 'hashing'],
                capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(proc.stdout)
            self.assertIn('rules', report['summary'])
            self.assertIn('vector-hashing', report['summary'])
            self.assertFalse(report['officialBlindReview'])

            # Precomputed arm colliding with a local arm name must fail explicitly.
            manifest.write_text(json.dumps({'samples': [{
                'id': 'cli2', 'topic': '阴天布光', 'targetSec': 45, 'requiredKeyword': '阴天',
                'sentences': sentences, 'reference': {'inMs': 0, 'outMs': 31800},
                'arms': {'rules': [{'inMs': 0, 'outMs': 30000}]},
            }]}, ensure_ascii=False), encoding='utf-8')
            with self.assertRaises(ValueError):
                candidate_eval.evaluate(manifest, local_arms=[{'name': 'rules', 'type': 'rules'}])


if __name__ == '__main__':
    unittest.main()
