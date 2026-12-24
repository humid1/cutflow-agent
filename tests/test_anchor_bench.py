import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

EVALUATION = Path(__file__).parent / 'evaluation'
sys.path.insert(0, str(EVALUATION))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'workers' / 'media'))

import anchor_bench  # noqa: E402
from revision_render import render_verified  # noqa: E402


class AnchorBenchTest(unittest.TestCase):
    def test_measure_latencies_percentiles_and_failures(self):
        result = anchor_bench.measure_latencies(lambda i: None, runs=20)
        self.assertEqual(result['successfulRuns'], 20)
        self.assertEqual(result['failureCount'], 0)
        self.assertTrue(result['complete20Runs'])
        self.assertIsNotNone(result['p95Ms'])
        # Deterministic percentile check via stubbed time.monotonic:
        import unittest.mock as mock
        vals = iter(sum(([float(i), float(i) + (i / 1000.0)] for i in range(1, 21)), []))
        with mock.patch.object(anchor_bench.time, 'monotonic', side_effect=lambda: next(vals)):
            measured = anchor_bench.measure_latencies(lambda i: None, runs=20)
        self.assertAlmostEqual(measured['medianMs'], 10.5, places=1)
        self.assertAlmostEqual(measured['p95Ms'], 19.0, places=1)

        calls = []
        def flaky(i):
            calls.append(i)
            if i % 3 == 0:
                raise RuntimeError('boom')
        failed = anchor_bench.measure_latencies(flaky, runs=6)
        self.assertEqual(failed['failureCount'], 2)
        self.assertEqual(failed['successfulRuns'], 4)
        self.assertFalse(failed['complete20Runs'])
        targets = anchor_bench.check_latency_targets(analysis_ms=failed, export_ms=result)
        self.assertFalse(targets['targetsMet'])

    def test_synthetic_flash_and_tone_anchors_detected_and_scored_after_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = folder / 'anchor_src.mp4'
            # Anchors at 5000, 15000, 25000, 45000 ms (relative to edit start 2000 -> 3000, 13000, 23000, 43000).
            anchors_ms = [5000, 15000, 25000, 45000]
            anchor_bench.make_synthetic_anchor_source(source, duration_s=50.0, anchors_ms=anchors_ms)
            src_pulses = anchor_bench.pulse_times_seconds(source)
            self.assertEqual(len(src_pulses), 4, src_pulses)
            for expected, observed in zip(anchors_ms, src_pulses):
                self.assertAlmostEqual(expected / 1000, observed, delta=0.08)

            edit_doc = {'edit': {'source': {'inMs': 2000, 'outMs': 47000}, 'layout': 'contain', 'captions': []}}
            for quality, name in (('preview', 'preview.mp4'), ('export', 'export.mp4')):
                # Make a real render with FFmpeg using edit interval 2000..47000.
                target = folder / name
                out = subprocess.run([
                    'ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-i', str(source),
                    '-filter_complex',
                    f'[0:v]trim=start=2:end=47,setpts=PTS-STARTPTS,scale=540:960:force_original_aspect_ratio=decrease,pad=540:960:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30[v];'
                    '[0:a]atrim=start=2:end=47,asetpts=PTS-STARTPTS,aresample=48000[a]',
                    '-map', '[v]', '-map', '[a]', '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'aac',
                    str(target)], capture_output=True, text=True, encoding='utf-8')
                self.assertEqual(out.returncode, 0, out.stderr)
            result = anchor_bench.evaluate_anchor_media(
                anchors_ms, 50000, 2000, 47000, folder / 'preview.mp4', folder / 'export.mp4')
            self.assertEqual(result['expectedRelAnchorMs'], [3000, 13000, 23000, 43000])
            self.assertTrue(result['mechanicalPass'], json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    unittest.main()
