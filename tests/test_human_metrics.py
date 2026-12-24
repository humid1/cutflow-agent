import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVALUATION = ROOT / 'tests' / 'evaluation'
sys.path.insert(0, str(EVALUATION))
sys.path.insert(0, str(ROOT / 'apps' / 'api'))
import human_metrics  # noqa: E402
from local_jobs import LocalJobs  # noqa: E402


class HumanMetricsTest(unittest.TestCase):
    def test_five_person_savings_with_failed_and_negative_pairs(self):
        pairs = [
            {'pairId': 'p1-a', 'personId': 'u1', 'baselineSeconds': 600, 'cutflowSeconds': 360, 'completed': True, 'difficultyComparable': True},
            {'pairId': 'p2-a', 'personId': 'u2', 'baselineSeconds': 500, 'cutflowSeconds': 250, 'completed': True, 'difficultyComparable': True},
            {'pairId': 'p3-a', 'personId': 'u3', 'baselineSeconds': 400, 'cutflowSeconds': 320, 'completed': True, 'difficultyComparable': True},
            {'pairId': 'p4-a', 'personId': 'u4', 'baselineSeconds': 800, 'cutflowSeconds': 480, 'completed': True, 'difficultyComparable': True},
            # Negative saving (CutFlow slower) must NOT be dropped; 10% is kept and pulls median down to 40%.
            {'pairId': 'p5-a', 'personId': 'u5', 'baselineSeconds': 200, 'cutflowSeconds': 180, 'completed': True, 'difficultyComparable': True},
            # Failed pair and non-comparable pair must be excluded from 5 valid pairs and listed explicitly.
            {'pairId': 'p6-a', 'personId': 'u6', 'baselineSeconds': 300, 'cutflowSeconds': None, 'completed': False, 'difficultyComparable': True},
            {'pairId': 'p7-a', 'personId': 'u7', 'baselineSeconds': 300, 'cutflowSeconds': 150, 'completed': True, 'difficultyComparable': False},
        ]
        res = human_metrics.evaluate_human_savings(pairs, official=True)
        self.assertEqual(res['totalAttemptedPairs'], 7)
        self.assertEqual(res['validPairs'], 5)
        self.assertEqual(res['distinctValidPersons'], 5)
        self.assertEqual(res['excludedOrFailedCount'], 2)
        # Ratios: 0.4, 0.5, 0.2, 0.4, 0.1 -> sorted [0.1, 0.2, 0.4, 0.4, 0.5], median 0.4 (40%).
        self.assertAlmostEqual(res['medianSavingsRatio'], 0.4, places=4)
        self.assertTrue(res['meetsTarget'])

        # If u5 is replaced by u1 second pair, distinctValidPersons=4 -> cannot pass 5-person target.
        cheat = list(pairs[:4]) + [{'pairId': 'p1-b', 'personId': 'u1', 'baselineSeconds': 200, 'cutflowSeconds': 100,
                                    'completed': True, 'difficultyComparable': True}]
        cres = human_metrics.evaluate_human_savings(cheat, official=True)
        self.assertEqual(cres['validPairs'], 5)
        self.assertEqual(cres['distinctValidPersons'], 4)
        self.assertFalse(cres['meetsTarget'])

        # Synthetic records never pass.
        syn = [dict(p, synthetic=True) for p in pairs[:5]]
        self.assertFalse(human_metrics.evaluate_human_savings(syn, official=True)['meetsTarget'])

        # Below 30% median fails target.
        slow = [dict(p, cutflowSeconds=p['baselineSeconds'] * 0.85) for p in pairs[:5]]
        self.assertFalse(human_metrics.evaluate_human_savings(slow, official=True)['meetsTarget'])

    def test_eight_stage_timeline_reports_failures_and_never_zero_fills_missing_human_time(self):
        base = {'fileSummary': 1000, 'upload': 20000, 'queue': 3000, 'transcribe': 60000,
                'pick': 8000, 'humanReview': 40000, 'preview': 30000, 'export': 80000}
        records = [{'id': f't{i}', 'completed': True, 'stagesMs': dict(base)} for i in range(20)]
        res = human_metrics.summarize_stage_timelines(records, official=True)
        self.assertTrue(res['attemptSummary']['official20Complete'])
        self.assertEqual(res['totalSelectionToFirstPlayableMs']['median'], 242000)
        self.assertEqual(res['stageDurations']['humanReview']['median'], 40000)

        # Add one failed attempt and one record missing humanReview -> 8-stage complete stays 20 out of 22 attempts.
        records.append({'id': 'fail1', 'completed': False, 'stagesMs': {'upload': 5000}, 'failureReason': 'HEVC rejected'})
        partial = dict(base)
        partial['humanReview'] = None
        records.append({'id': 'no-human-timing', 'completed': True, 'stagesMs': partial})
        r2 = human_metrics.summarize_stage_timelines(records, official=True)
        self.assertEqual(r2['attemptSummary']['totalAttemptsReported'], 22)
        self.assertEqual(r2['attemptSummary']['completedAttempts'], 21)
        self.assertEqual(r2['attemptSummary']['failedAttempts'], 1)
        self.assertEqual(r2['attemptSummary']['complete8StageSamples'], 20)
        self.assertEqual(r2['missingStageCounts']['humanReview'], 1)
        self.assertFalse(r2['attemptSummary']['official20Complete'])
        self.assertEqual(r2['failures'], [{'id': 'fail1', 'failureReason': 'HEVC rejected'}])
        self.assertEqual(r2['stageDurations']['humanReview']['count'], 20)

    def test_extract_machine_stage_timelines_leaves_human_stages_null(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'jobs.sqlite'
            jobs = LocalJobs(db_path)
            j1 = jobs.create('analyze', {'projectId': 'p1'})
            claim = jobs.claim(kind='analyze')
            jobs.set_stage(j1, claim['token'], 'transcribe')
            jobs.finish(j1, claim['token'], {'candidates': []})
            j2 = jobs.create('export', {'projectId': 'p1'})
            jobs.cancel(j2)
            summary = human_metrics.extract_machine_stage_timelines(db_path)
            self.assertEqual(summary['attemptSummary']['totalAttemptsReported'], 2)
            self.assertEqual(summary['missingStageCounts']['humanReview'], 1)
            self.assertEqual(summary['stageDurations']['humanReview']['count'], 0)
            self.assertIn('extractionScope', summary)
            # Distinguish export cancellation shown in failures.
            self.assertEqual(len(summary['failures']), 1)


if __name__ == '__main__':
    unittest.main()
