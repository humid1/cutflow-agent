import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

EVALUATION = Path(__file__).resolve().parent / 'evaluation'
sys.path.insert(0, str(EVALUATION))
import boundary_eval  # noqa: E402


class BoundaryEvalTest(unittest.TestCase):
    def test_identical_and_offset_sentences_produce_expected_median_and_p95(self):
        ref = [
            {'id': 'r1', 'startMs': 1000, 'endMs': 5000, 'text': '第一句介绍布光原则。'},
            {'id': 'r2', 'startMs': 6000, 'endMs': 11000, 'text': '第二句说明侧光角度。'},
            {'id': 'r3', 'startMs': 12000, 'endMs': 17000, 'text': '第三句总结注意事项。'},
        ]
        exact = boundary_eval.evaluate_boundaries(ref, ref)
        self.assertEqual(exact['matchedBoundaries']['allBoundaryAbsError']['medianMs'], 0)
        self.assertEqual(exact['cutPoints']['absError']['medianMs'], 0)
        self.assertEqual(exact['cutPoints']['coverageRate'], 1.0)

        # Shift hypothesis by a fixed offset: start/end errors all 200 ms, internal cut errors 0 if both shifted.
        hyp_shift = [dict(s, startMs=s['startMs'] + 200, endMs=s['endMs'] + 200) for s in ref]
        shifted = boundary_eval.evaluate_boundaries(ref, hyp_shift)
        self.assertEqual(shifted['matchedBoundaries']['startAbsError']['medianMs'], 200)
        self.assertEqual(shifted['matchedBoundaries']['endAbsError']['medianMs'], 200)
        self.assertEqual(shifted['cutPoints']['absError']['medianMs'], 200)

        # Direct P95 formula check: 20 values 10..200 in steps of 10 -> 19th ascending = 190.
        d = boundary_eval.distribution_ms([float(i * 10) for i in range(1, 21)])
        self.assertEqual(d['medianMs'], 105.0)
        self.assertEqual(d['p95Ms'], 190.0)

    def test_zero_pause_back_to_back_segments_and_split_merge_handling(self):
        ref = [
            {'id': 'r1', 'startMs': 1000, 'endMs': 2900, 'text': '桃園市中正路'},
            {'id': 'r2', 'startMs': 4200, 'endMs': 6400, 'text': '高鐵聯外公路臺南段'},
            {'id': 'r3', 'startMs': 7800, 'endMs': 9800, 'text': '瑞平公路'},
        ]
        # Whisper-like output: touching boundaries swallowing silence into preceding sentence.
        hyp = [
            {'id': 's1', 'startMs': 500, 'endMs': 3900, 'text': '桃園市中正路'},
            {'id': 's2', 'startMs': 3900, 'endMs': 7100, 'text': '高鐵聯外公路台南斷'},
            {'id': 's3', 'startMs': 7100, 'endMs': 9900, 'text': '瑞平公路'},
        ]
        res = boundary_eval.evaluate_boundaries(ref, hyp, truth_source='audio-silence-auto')
        self.assertFalse(res['officialEligible'])
        self.assertFalse(res['humanVerified'])
        self.assertEqual(res['counts']['matchedSentences'], 3)
        # Start errors: 500, 300, 700 -> median 500; end errors: 1000, 700, 100 -> median 700.
        self.assertEqual(res['matchedBoundaries']['startAbsError']['medianMs'], 500)
        self.assertEqual(res['matchedBoundaries']['endAbsError']['medianMs'], 700)
        # Reference cuts at (2900+4200)/2=3550 and (6400+7800)/2=7100; hyp cuts at 3900 and 7100.
        self.assertEqual(res['cutPoints']['absError']['medianMs'], 175.0)

        # Merge case: two reference sentences recognised as one segment -> 1 unmatched ref, cut missing.
        merged_hyp = [{'id': 'm1', 'startMs': 900, 'endMs': 6500, 'text': '桃園市中正路高鐵聯外公路臺南段'},
                      {'id': 'm2', 'startMs': 7800, 'endMs': 9900, 'text': '瑞平公路'}]
        mres = boundary_eval.evaluate_boundaries(ref, merged_hyp)
        self.assertEqual(mres['counts']['unmatchedReferenceSentences'], 1)
        self.assertEqual(mres['cutPoints']['missingCutCount'], 1)
        self.assertLess(mres['cutPoints']['coverageRate'], 1.0)

    def test_manifest_official_gate_rejects_auto_truth_failures_and_non_official(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            ref = [{'id': 'r1', 'startMs': 1000, 'endMs': 5000, 'text': '测试第一句'},
                   {'id': 'r2', 'startMs': 6000, 'endMs': 10000, 'text': '测试第二句'}]
            (d / 'ref.json').write_text(json.dumps(ref), encoding='utf-8')
            (d / 'hyp.json').write_text(json.dumps(ref), encoding='utf-8')
            manifest = {'truthSource': 'human', 'humanVerified': True, 'samples': [
                {'id': 'a', 'reference': 'ref.json', 'hypothesis': 'hyp.json'}]}
            mp = d / 'm.json'
            mp.write_text(json.dumps(manifest), encoding='utf-8')

            not_requested = boundary_eval.evaluate_manifest(mp, official=False)
            self.assertFalse(not_requested['officialEligible'])
            requested = boundary_eval.evaluate_manifest(mp, official=True)
            self.assertTrue(requested['officialEligible'])

            manifest['truthSource'] = 'audio-silence-auto'
            mp.write_text(json.dumps(manifest), encoding='utf-8')
            auto = boundary_eval.evaluate_manifest(mp, official=True)
            self.assertFalse(auto['officialEligible'])

            # Add a broken sample -> failedSamples=1, CLI batch exits 1.
            manifest['truthSource'] = 'human'
            manifest['samples'].append({'id': 'bad', 'reference': 'missing.json', 'hypothesis': 'hyp.json'})
            mp.write_text(json.dumps(manifest), encoding='utf-8')
            proc = subprocess.run(
                [sys.executable, str(EVALUATION / 'boundary_eval.py'), 'batch', '--manifest', str(mp), '--official'],
                capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(proc.returncode, 1)
            data = json.loads(proc.stdout)
            self.assertEqual(data['summary']['failedSamples'], 1)
            self.assertFalse(data['officialEligible'])

    def test_reference_from_silence_finds_real_tone_intervals(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / 'tones.wav'
            subprocess.run([
                'ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-f', 'lavfi', '-i',
                "aevalsrc='if(between(t,0.5,2.5)+between(t,4,6),0.5*sin(2*PI*440*t),0)':s=16000:d=7",
                str(wav)], check=True, timeout=60)
            segs = boundary_eval.reference_from_silence(wav, noise_db=-40, min_silence_s=0.35)
            self.assertEqual(len(segs), 2)
            self.assertAlmostEqual(segs[0]['startMs'], 500, delta=120)
            self.assertAlmostEqual(segs[0]['endMs'], 2500, delta=120)
            self.assertAlmostEqual(segs[1]['startMs'], 4000, delta=120)


if __name__ == '__main__':
    unittest.main()
