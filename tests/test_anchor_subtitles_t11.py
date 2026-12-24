import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

EVALUATION = Path(__file__).resolve().parent / 'evaluation'
sys.path.insert(0, str(EVALUATION))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'workers' / 'media'))

import anchor_bench  # noqa: E402
from render import render, srt_document, project_cues  # noqa: E402


class AnchorSubtitlesAndT11Test(unittest.TestCase):
    def test_srt_and_burned_caption_anchors_detect_errors_and_shifts(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            src = folder / 'src.mp4'
            anchor_bench.make_synthetic_anchor_source(src, 50.0, [5000, 20000, 40000])
            cues = [
                {'startMs': 3000, 'endMs': 6000, 'text': '第一句测试字幕'},
                {'startMs': 12000, 'endMs': 15200, 'text': '第二句测试字幕'},
                {'startMs': 30000, 'endMs': 33400, 'text': '第三句测试字幕'},
            ]
            edit = {'inMs': 2000, 'outMs': 47000, 'layout': 'contain', 'cues': cues, 'style': 'bold'}
            clean_edit = dict(edit, cues=[])
            p, pc, e, ec = (folder / n for n in ('p.mp4', 'pc.mp4', 'e.mp4', 'ec.mp4'))
            render(src, p, edit, 'preview')
            render(src, pc, clean_edit, 'preview')
            render(src, e, edit, 'export')
            render(src, ec, clean_edit, 'export')
            rel = project_cues(cues, 2000, 47000)
            srt = folder / 'subs.srt'
            srt.write_text(srt_document(rel), encoding='utf-8')
            res = anchor_bench.evaluate_subtitle_anchors(
                rel, srt_path=srt, rendered_versions={'preview': (p, pc), 'export': (e, ec)})
            self.assertTrue(res['passes'], json.dumps(res, ensure_ascii=False, indent=2)[:2000])
            self.assertEqual(res['srt']['maxAbsErrorMs'], 0)
            self.assertLessEqual(res['burnedIn']['preview']['maxAbsErrorMs'], 100)

            # Negative: SRT shifted by +450 ms -> fails >100 ms threshold.
            bad_srt = folder / 'bad.srt'
            bad_srt.write_text(srt_document([dict(c, startMs=c['startMs'] + 450, endMs=c['endMs'] + 450) for c in rel]), encoding='utf-8')
            srt_bad = anchor_bench.compare_srt_cues(rel, bad_srt)
            self.assertFalse(srt_bad['passes'])
            self.assertAlmostEqual(srt_bad['maxAbsErrorMs'], 450, delta=2)

            # Bad SRT overlapping cues is rejected by parser.
            overlap_srt = folder / 'overlap.srt'
            overlap_srt.write_text('1\n00:00:01,000 --> 00:00:03,000\nA\n\n2\n00:00:02,000 --> 00:00:04,000\nB\n', encoding='utf-8')
            with self.assertRaises(ValueError):
                anchor_bench.parse_srt(overlap_srt.read_text(encoding='utf-8'))

    def test_t11_rotation_vfr_and_av_skew_preserved_and_negatives_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            anchors = [5000, 15000, 25000, 45000]
            src = folder / 't11.mp4'
            info = anchor_bench.make_t11_source(src, 50.0, anchors, av_offset_ms=350, rotation=90, vfr=True)
            self.assertEqual(info['codedRotationDegrees'], 90)
            self.assertTrue(info['isVfr'], info['frameGapsMsSample'])

            for layout in ('contain', 'cover'):
                edit = {'inMs': 2000, 'outMs': 47000, 'layout': layout, 'cues': []}
                p, e = folder / f'p-{layout}.mp4', folder / f'e-{layout}.mp4'
                render(src, p, edit, 'preview')
                render(src, e, edit, 'export')
                res = anchor_bench.evaluate_t11_timing(
                    src, p, e, 2000, 47000, anchors, 350, expected_rotation=90, require_vfr=True, layout=layout)
                self.assertTrue(res['mechanicalPass'], json.dumps(res, ensure_ascii=False)[:2000])
                self.assertLessEqual(res['maxCrossVersionDeltaFrames'], 1.0)

            # Negative 1: rendered output with extra transpose -> orientation fails.
            ntp, nte = folder / 'np.mp4', folder / 'ne.mp4'
            for out, w, h in ((ntp, 540, 960), (nte, 1080, 1920)):
                subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', str(src), '-vf',
                                f'transpose=1,scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps=30',
                                '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'copy', str(out)],
                               check=True, timeout=120)
            neg1 = anchor_bench.evaluate_t11_timing(src, ntp, nte, 2000, 47000, anchors, 350,
                                                    expected_rotation=90, require_vfr=True)
            self.assertFalse(neg1['mechanicalPass'])
            self.assertFalse(neg1['versions']['preview']['orientation']['passes'])

            # Negative 2: source without A/V skew checked against expected 350 ms skew.
            no_off = folder / 'no_off.mp4'
            anchor_bench.make_t11_source(no_off, 50.0, anchors, av_offset_ms=0, rotation=90, vfr=True)
            edit = {'inMs': 2000, 'outMs': 47000, 'layout': 'contain', 'cues': []}
            p, e = folder / 'p.mp4', folder / 'e.mp4'
            render(no_off, p, edit, 'preview')
            render(no_off, e, edit, 'export')
            neg2 = anchor_bench.evaluate_t11_timing(src, p, e, 2000, 47000, anchors, 350,
                                                    expected_rotation=90, require_vfr=True)
            self.assertFalse(neg2['mechanicalPass'])
            self.assertFalse(neg2['versions']['preview']['avSkew']['passes'])

    def test_t11_last_pulse_trimmed_out_keeps_flash_pulse_alignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            # Last anchor flash at 46000 is inside [2000, 47000), but its +1500 ms delayed
            # audio pulse lands at source 47500 (clip-relative 45500 > 45000 duration) -> trimmed out.
            anchors = [5000, 15000, 25000, 46000]
            src = folder / 't11-trim.mp4'
            anchor_bench.make_t11_source(src, 52.0, anchors, av_offset_ms=1500, rotation=0, vfr=False)
            edit = {'inMs': 2000, 'outMs': 47000, 'layout': 'contain', 'cues': []}
            p, e = folder / 'tp.mp4', folder / 'te.mp4'
            render(src, p, edit, 'preview')
            render(src, e, edit, 'export')
            res = anchor_bench.evaluate_t11_timing(src, p, e, 2000, 47000, anchors, 1500,
                                                   expected_rotation=0, require_vfr=False)
            self.assertTrue(res['mechanicalPass'], json.dumps(res, ensure_ascii=False)[:2000])
            self.assertEqual(len(res['versions']['preview']['flash']['anchors']), 4)
            self.assertEqual(len(res['versions']['preview']['pulse']['anchors']), 3)
            self.assertEqual(len(res['versions']['preview']['avSkew']['rows']), 3)


if __name__ == '__main__':
    unittest.main()
