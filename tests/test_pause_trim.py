import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

EVALUATION = Path(__file__).parent / 'evaluation'
sys.path.insert(0, str(EVALUATION))
import pause_trim  # noqa: E402


class PauseTrimTest(unittest.TestCase):
    def test_proposal_confirmation_and_real_ffmpeg_render_match_edl(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = folder / 'pauses.mp4'
            # Speech-like sine segments with two long silent pauses (1.5s, 2.0s) between them.
            # t: 0-1s silence (edge), 1-6s tone, 6-7.5s silence, 7.5-12.5s tone, 12.5-14.5s silence,
            #    14.5-19.5s tone, 19.5-21s silence (tail).
            filter_complex = (
                "aevalsrc='if(between(t,1,6)+between(t,7.5,12.5)+between(t,14.5,19.5),0.2*sin(2*PI*440*t),0)':s=16000:d=21[a]"
            )
            cmd = [
                'ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
                '-f', 'lavfi', '-i', 'color=c=black:s=320x180:r=30:d=21',
                '-filter_complex', filter_complex, '-map', '0:v', '-map', '[a]',
                '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'aac', '-ar', '48000', str(source),
            ]
            subprocess.run(cmd, check=True, capture_output=True, timeout=120)

            proposal = pause_trim.propose(source, min_pause_ms=600, silence_db=-40.0, edge_buffer_ms=200)
            self.assertEqual(proposal['status'], 'PROPOSAL_ONLY_NEEDS_HUMAN_CONFIRMATION')
            self.assertGreaterEqual(len(proposal['proposedPauses']), 2)
            # Protect a word interval overlapping one pause -> it is excluded from suggestions.
            protected = pause_trim.propose(
                source, min_pause_ms=600, silence_db=-40.0, edge_buffer_ms=200,
                protected_intervals=[(5900, 7600)])
            self.assertLess(len(protected['proposedPauses']), len(proposal['proposedPauses']))

            # Human selects only the second proposed pause to remove.
            target_pause = proposal['proposedPauses'][-1]
            removals = pause_trim.confirm(proposal, remove_ids=[target_pause['id']])
            self.assertEqual(len(removals), 1)
            self.assertEqual(removals[0]['inMs'], target_pause['inMs'])
            with self.assertRaises(ValueError):
                pause_trim.confirm(proposal, remove_ids=['nonexistent'])

            out_video = folder / 'out.mp4'
            result = pause_trim.process(source, out_video, removals, proposal_info={'proposalOnly': True})
            self.assertTrue(out_video.is_file())
            self.assertEqual(result['expectedOutputDurationMs'], result['edl'][-1]['outputOutMs'])
            self.assertLessEqual(abs(result['durationErrorMs']), 120, result)
            self.assertGreater(result['removedTotalMs'], 1000)
            self.assertEqual(result['status'], 'OFFLINE_PROTOTYPE_REQUIRES_LISTENING_REVIEW')

            # Multi-segment removal concatenates in source order and EDL accumulates monotonically.
            two = pause_trim.confirm(proposal)  # all proposed pauses
            keeps = pause_trim.build_keep_segments(result['sourceDurationMs'], two)
            edl = pause_trim.build_edl(keeps)
            for prev, cur in zip(edl, edl[1:]):
                self.assertEqual(prev['outputOutMs'], cur['outputInMs'])
                self.assertLess(prev['sourceOutMs'], cur['sourceInMs'])

            # CLI workflow: propose --protected -> render --removals removeIds --proposal.
            protected_file = folder / 'protected.json'
            protected_file.write_text(json.dumps([{'inMs': 5900, 'outMs': 7600}]), encoding='utf-8')
            prop_path = folder / 'proposal.json'
            script = str(EVALUATION / 'pause_trim.py')
            p1 = subprocess.run([sys.executable, script, 'propose', '--source', str(source), '--out', str(prop_path),
                                 '--min-pause-ms', '600', '--silence-db', '-40', '--protected', str(protected_file)],
                                capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(p1.returncode, 0, p1.stderr)
            prop_json = json.loads(prop_path.read_text(encoding='utf-8'))
            self.assertTrue(prop_json['proposedPauses'])
            remove_spec = folder / 'remove.json'
            remove_spec.write_text(json.dumps({'removeIds': [prop_json['proposedPauses'][0]['id']]}), encoding='utf-8')
            out_cli = folder / 'cli_out.mp4'
            edl_cli = folder / 'cli_edl.json'
            p2 = subprocess.run([sys.executable, script, 'render', '--source', str(source),
                                 '--removals', str(remove_spec), '--proposal', str(prop_path),
                                 '--out-video', str(out_cli), '--edl-out', str(edl_cli)],
                                capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(p2.returncode, 0, p2.stderr)
            self.assertTrue(out_cli.is_file())
            edl_json = json.loads(edl_cli.read_text(encoding='utf-8'))
            self.assertLessEqual(abs(edl_json['durationErrorMs']), 120)


if __name__ == '__main__':
    unittest.main()
