import importlib.util
import sys
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'workers/media'))
sys.path.insert(0, str(ROOT / 'packages/planner'))
spec = importlib.util.spec_from_file_location('revision_render', ROOT / 'workers/media/revision_render.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
from edit import build_edit
from planner import Sentence
from render import project_cues, render


class RevisionRenderTest(unittest.TestCase):
    def test_external_srt_matches_hard_subtitle_ass_timing_and_text(self):
        from render import ass_document, ass_text
        sentences = [Sentence('s1', 10000, 30000, '阴天。'), Sentence('s2', 30000, 50000, '窗边。')]
        cues = [{'id': 'c1', 'startMs': 10500, 'endMs': 13000, 'text': '测光'},
                {'id': 'c2', 'startMs': 31000, 'endMs': 36000, 'text': '窗边'},
                {'id': 'c3', 'startMs': 56000, 'endMs': 59000, 'text': '片外'}]
        edit = build_edit(sentences, cues, 60000, 's1', 's2', '阴天',
                          [{'cueId': 'c1', 'text': '侧光 <亮>'}], 'contain')
        revision = {'revision': 3, 'edit': edit}
        spec = module.render_spec(revision)
        burned = project_cues(spec['cues'], spec['inMs'], spec['outMs'])
        srt = module.revision_srt(revision)
        self.assertEqual(srt, module.srt_document(burned))
        self.assertNotIn('片外', srt)
        self.assertEqual(len(burned), 2)
        self.assertEqual([(c['startMs'], c['endMs']) for c in burned], [(500, 3000), (21000, 26000)])
        # Every ASS event (centisecond start/end) and text matches the SRT cue.
        from render import ass_timestamp
        events = [line for line in ass_document(burned).splitlines() if line.startswith('Dialogue:')]
        blocks = [block.splitlines() for block in srt.strip().split('\n\n')]
        self.assertEqual(len(events), len(blocks))
        import html
        for cue, event, block in zip(burned, events, blocks):
            left = cue['startMs'] // 10 * 10
            right = cue['endMs'] // 10 * 10
            self.assertIn(f"{ass_timestamp(left // 10)},{ass_timestamp(right // 10)}", event)
            start_srt, end_srt = block[1].split(' --> ')
            to_ms = lambda value: int(value[:2]) * 3600000 + int(value[3:5]) * 60000 + int(value[6:8]) * 1000 + int(value[9:12])
            self.assertEqual((to_ms(start_srt), to_ms(end_srt)), (left, right))
            self.assertEqual(event.split(',,')[-1], ass_text(html.unescape(block[2])))

    def test_saved_edit_maps_captions_to_source_and_back_once(self):
        sentences = [Sentence('s1', 130000, 175000, '阴天的窗边布光。')]
        cues = [{'id': 'c1', 'startMs': 148000, 'endMs': 150000, 'text': '测光'}]
        edit = build_edit(sentences, cues, 180000, 's1', 's1', '阴天', [{'cueId': 'c1', 'text': '侧光'}], 'contain')
        spec = module.render_spec({'revision': 2, 'edit': edit})
        self.assertEqual(spec['cues'], [{'startMs': 148000, 'endMs': 150000, 'text': '侧光'}])
        self.assertEqual(project_cues(spec['cues'], spec['inMs'], spec['outMs']),
                         [{'startMs': 18000, 'endMs': 20000, 'text': '侧光'}])

    def test_rejects_out_of_range_and_overlapping_captions(self):
        revision = {'edit': {'source': {'inMs': 1000, 'outMs': 3000}, 'layout': 'contain',
                             'captions': [{'startMs': 0, 'endMs': 1001, 'text': '一'},
                                          {'startMs': 1000, 'endMs': 2000, 'text': '二'}]}}
        with self.assertRaisesRegex(ValueError, 'caption'):
            module.render_spec(revision)

    def test_validated_revision_renders_playable_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, output = Path(tmp) / 'source.mp4', Path(tmp) / 'preview.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=s=160x90:r=1:d=23',
                            '-f', 'lavfi', '-i', 'sine=duration=23', '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
            edit = build_edit([Sentence('s1', 1000, 21000, '阴天')],
                              [{'id': 'c1', 'startMs': 5000, 'endMs': 6000, 'text': 'subtitle'}],
                              23000, 's1', 's1', '阴天', [], 'contain')
            module.render_verified(source, output, {'revision': 1, 'edit': edit}, 'preview')
            info = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-show_format', '-show_streams',
                                               '-of', 'json', str(output)], check=True, capture_output=True, text=True).stdout)
            self.assertAlmostEqual(float(info['format']['duration']), 20, delta=0.1)
            self.assertEqual({s['codec_type'] for s in info['streams']}, {'video', 'audio'})

    def test_failed_quality_check_preserves_existing_output(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            source, output = Path(tmp) / 'source.mp4', Path(tmp) / 'output.mp4'
            source.write_bytes(b'source')
            output.write_bytes(b'existing')
            revision = {'edit': {'source': {'inMs': 0, 'outMs': 1000}, 'layout': 'contain', 'captions': []}}
            def bad_render(source, target, spec, quality):
                target.write_bytes(b'broken')
            with patch.object(module, 'render', side_effect=bad_render):
                with self.assertRaisesRegex(ValueError, 'validation'):
                    module.render_verified(source, output, revision, 'preview')
            self.assertEqual(output.read_bytes(), b'existing')
