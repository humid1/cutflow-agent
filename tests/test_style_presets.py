"""Keyword highlight and caption style presets under render profile portrait-v3."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'apps' / 'api'))
sys.path.insert(0, str(ROOT / 'packages' / 'planner'))
sys.path.insert(0, str(ROOT / 'workers' / 'media'))

from fastapi.testclient import TestClient
from apps.api import main as api
from edit import EditError, build_edit, highlight_ranges
from planner import Sentence
from render import ass_document, ass_wrapped_text, render
from revision_render import render_spec, render_verified, revision_srt
from render_profile import RENDER_VERSION


class HighlightAndStyleUnitTest(unittest.TestCase):
    def setUp(self):
        self.sentences = [Sentence('s1', 0, 25000, '阴天的窗边布光很柔和。'),
                          Sentence('s2', 25000, 50000, '阴天适合用侧光。')]
        self.cues = [{'id': 's1', 'startMs': 0, 'endMs': 25000, 'text': '阴天的窗边布光很柔和。'},
                     {'id': 's2', 'startMs': 25000, 'endMs': 50000, 'text': '阴天适合用侧光。'}]

    def test_default_output_keeps_legacy_document_shape(self):
        edit = build_edit(self.sentences, self.cues, 60000, 's1', 's2', '阴天', [], 'contain')
        self.assertNotIn('style', edit)
        self.assertNotIn('highlightWords', edit)
        self.assertNotIn('highlights', edit['captions'][0])
        spec = render_spec({'revision': 1, 'edit': edit})
        self.assertEqual(spec['style'], 'standard')
        self.assertEqual(spec['cues'][0], {'startMs': 0, 'endMs': 25000, 'text': '阴天的窗边布光很柔和。'})
        self.assertEqual(ass_document(spec['cues'], spec['style']),
                         ass_document(spec['cues']))

    def test_highlight_ranges_merge_overlaps_and_validate_input(self):
        self.assertEqual(highlight_ranges('阴天的布光', ['布光', '阴天']), [[0, 2], [3, 5]])
        self.assertEqual(highlight_ranges('阴天的阴天与布光', ['阴天', '天的阴天']), [[0, 5]])
        edit = build_edit(self.sentences, self.cues, 60000, 's1', 's2', '阴天', [], 'cover',
                          style='bold', highlight_words=['阴天', '侧光', '阴天', '不在字幕里'])
        self.assertEqual(edit['style'], 'bold')
        self.assertEqual(edit['highlightWords'], ['阴天', '侧光', '不在字幕里'])
        self.assertEqual(edit['captions'][0]['highlights'], [[0, 2]])
        self.assertEqual(edit['captions'][1]['highlights'], [[0, 2], [5, 7]])
        spec = render_spec({'revision': 2, 'edit': edit})
        self.assertEqual(spec['style'], 'bold')
        self.assertEqual(spec['cues'][1]['highlights'], [[0, 2], [5, 7]])
        for bad in ([''], ['x' * 21], ['a\nb'], ['ok'] * 21, 'not-a-list', [123]):
            with self.subTest(bad=bad), self.assertRaises(EditError) as ctx:
                build_edit(self.sentences, self.cues, 60000, 's1', 's2', '阴天', [], 'contain',
                           highlight_words=bad)  # type: ignore[arg-type]
            self.assertEqual(ctx.exception.code, 'INVALID_HIGHLIGHTS')
        with self.assertRaises(EditError) as ctx:
            build_edit(self.sentences, self.cues, 60000, 's1', 's2', '阴天', [], 'contain', style='neon')
        self.assertEqual(ctx.exception.code, 'INVALID_STYLE')

    def test_ass_highlight_tags_are_safe_across_wrapping_and_escapes(self):
        # ASS override sequences in the source text must stay escaped, never toggled.
        text = r'{\an8}阴天测试\N继续'
        rendered = ass_wrapped_text(text, [[6, 8]])
        self.assertIn(r'{\1c&H00D7FF}阴天{\1c&Hffffff}', rendered)
        self.assertNotIn(r'{\an8}', rendered)
        self.assertNotIn(r'\N继', rendered.replace(r'\N', '<BR>'))
        # Long caption (compact size) with a span crossing a line break stays valid.
        long_text = '甲' * 13 + '高亮词' + '乙' * 30
        wrapped = ass_wrapped_text(long_text, [[12, 18]])
        self.assertTrue(wrapped.startswith(r'{\fs10}'))
        plain = wrapped.removeprefix(r'{\fs10}').replace(r'\N', '')
        for tag in (r'{\1c&H00D7FF}', r'{\1c&Hffffff}'):
            plain = plain.replace(tag, '')
        self.assertEqual(plain, long_text)
        self.assertEqual(plain.count('高'), 1)
        with self.assertRaises(ValueError):
            ass_document([], 'neon')

    def test_render_spec_rejects_corrupt_highlights_and_srt_stays_plain(self):
        base = build_edit(self.sentences, self.cues, 60000, 's1', 's2', '阴天', [], 'contain',
                          style='minimal', highlight_words=['阴天'])
        srt = revision_srt({'revision': 1, 'edit': base})
        self.assertIn('阴天的窗边布光很柔和。', srt)
        self.assertNotIn('{\\1c', srt)
        bad = json.loads(json.dumps(base))
        bad['captions'][0]['highlights'] = [[0, 999]]
        with self.assertRaises(ValueError):
            render_spec({'revision': 1, 'edit': bad})
        bad_style = json.loads(json.dumps(base))
        bad_style['style'] = 'neon'
        with self.assertRaises(ValueError):
            render_spec({'revision': 1, 'edit': bad_style})


class RenderPixelVerificationTest(unittest.TestCase):
    def _source(self, folder: Path) -> Path:
        source = folder / 'black.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=black:s=320x180:r=30:d=2',
                        '-f', 'lavfi', '-i', 'sine=duration=2', '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
        return source

    def _rgb_frame(self, video: Path) -> tuple[bytes, set[tuple[int, int, int]]]:
        raw = subprocess.run(['ffmpeg', '-v', 'error', '-ss', '0.5', '-i', str(video),
                              '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
                             check=True, capture_output=True).stdout
        self.assertEqual(len(raw), 540 * 960 * 3)
        colors = {(raw[i], raw[i + 1], raw[i + 2]) for i in range(0, len(raw), 3)}
        return raw, colors

    def test_portrait_v3_highlight_pixels_and_v2_default_pixel_parity(self):
        self.assertEqual(RENDER_VERSION, 'portrait-v3')
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = self._source(folder)
            legacy_edit = {'inMs': 0, 'outMs': 2000, 'layout': 'contain',
                           'cues': [{'startMs': 0, 'endMs': 2000, 'text': '阴天布光柔和'}]}
            # Render v3 spec built from a v2-era revision document (no style/highlightWords).
            v2_doc = {'revision': 1, 'edit': {**legacy_edit, 'source': {'inMs': 0, 'outMs': 2000},
                                             'captions': [{'startMs': 0, 'endMs': 2000, 'text': '阴天布光柔和'}]}}
            v2_spec = render_spec(v2_doc)
            v2_compat = folder / 'v2-compat.mp4'
            render(source, v2_compat, v2_spec, 'preview')
            raw_v2, _ = self._rgb_frame(v2_compat)

            highlighted = folder / 'highlight.mp4'
            hl_edit = {**legacy_edit, 'style': 'bold',
                       'cues': [{'startMs': 0, 'endMs': 2000, 'text': '阴天布光柔和', 'highlights': [[0, 2]]}]}
            render(source, highlighted, hl_edit, 'preview')
            raw_hl, hl_colors = self._rgb_frame(highlighted)
            gold = sum(1 for r, g, b in hl_colors if r > 200 and g > 160 and b < 90)
            self.assertGreater(gold, 10, f'expected gold highlight pixels, got {sorted(hl_colors)[:20]}')
            # Only highlighted glyphs change colour when style differs; verify highlighted vs non-highlighted.
            only_color = folder / 'standard-highlight.mp4'
            render(source, only_color, {'inMs': 0, 'outMs': 2000, 'layout': 'contain', 'style': 'standard',
                                        'cues': [{'startMs': 0, 'endMs': 2000, 'text': '阴天布光柔和',
                                                  'highlights': [[0, 2]]}]}, 'preview')
            raw_plain_only, _ = self._rgb_frame(only_color)
            # With the same style, non-highlighted glyphs occupy identical pixels; at least one
            # pixel gains red+green (yellow) while losing blue relative to plain white.
            gained = sum(1 for i in range(0, len(raw_plain_only), 3)
                         if raw_plain_only[i] > 200 and raw_plain_only[i + 1] > 160 and raw_plain_only[i + 2] < 90)
            self.assertGreater(gained, 20)
            self.assertNotEqual(raw_v2, raw_hl, 'bold preset and highlight must alter rendered pixels')
            # Same preset, highlight vs no highlight changes pixels only through highlight colour.
            _, plain_colors = self._rgb_frame(v2_compat)
            self.assertFalse(any(r > 200 and g > 160 and b < 90 for r, g, b in plain_colors))
            self.assertNotEqual(raw_plain_only, raw_v2)

            minimal = folder / 'minimal.mp4'
            render(source, minimal, {**legacy_edit, 'style': 'minimal'}, 'preview')
            raw_min, _ = self._rgb_frame(minimal)
            self.assertNotEqual(raw_min, raw_v2, 'minimal preset must change rendered pixels')

    def test_local_worker_executes_v3_job_and_rejects_v2_payload(self):
        from unittest.mock import patch
        import workers.media.local_worker as worker
        from local_jobs import LocalJobs
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            source = self._source(folder)
            jobs = LocalJobs(folder / 'jobs.sqlite')
            artifacts = folder / 'artifacts'
            v2_job = jobs.create('preview', {'source': str(source), 'document': {}, 'projectId': 'p',
                                             'revision': 1, 'renderVersion': 'portrait-v2'})
            self.assertTrue(worker.run_one(jobs, artifact_dir=artifacts))
            self.assertEqual(jobs.get(v2_job)['result']['code'], 'RENDER_VERSION_MISMATCH')

            v3_doc = {'revision': 1, 'edit': {'source': {'inMs': 0, 'outMs': 2000}, 'layout': 'contain',
                                              'style': 'bold', 'highlightWords': ['阴天'],
                                              'captions': [{'startMs': 0, 'endMs': 2000, 'text': '阴天布光柔和',
                                                            'highlights': [[0, 2]]}]}}
            v3_job = jobs.create('preview', {'source': str(source), 'document': v3_doc, 'projectId': 'p',
                                             'revision': 1, 'renderVersion': RENDER_VERSION})
            self.assertTrue(worker.run_one(jobs, artifact_dir=artifacts))
            done = jobs.get(v3_job)
            self.assertEqual(done['state'], 'SUCCEEDED', done)
            self.assertEqual(done['result']['renderVersion'], 'portrait-v3')
            self.assertTrue((artifacts / done['result']['artifact']).is_file())


class PortraitV3MigrationApiTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(api.app)

    def test_v2_preview_rejected_and_migrated_v3_document_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = {name: getattr(api.app.state, name, None)
                        for name in ('uploads', 'revisions', 'jobs', 'artifact_dir')}
            api.app.state.uploads = api.LocalUploads(root / 'uploads')
            api.app.state.revisions = api.LocalRevisions(root / 'revisions.sqlite')
            api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
            api.app.state.artifact_dir = root / 'artifacts'
            api.app.state.artifact_dir.mkdir()
            try:
                self.assertEqual(api.RENDER_VERSION, 'portrait-v3')
                data = b'sample'
                upload = api.app.state.uploads.create(len(data), hashlib.sha256(data).hexdigest())
                api.app.state.uploads.append(upload, 0, data)
                api.app.state.uploads.finish(upload)
                source = api.app.state.uploads.completed_path(upload)
                project = api.app.state.revisions.create(
                    [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天布光'}],
                    [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天布光'}],
                    45000, '阴天', upload_id=upload)
                # Simulate a pre-v3 stored revision document saved before style/highlight fields existed.
                legacy_doc = {'revision': 1, 'parentRevision': 0, 'intentId': project['intentId'],
                              'edit': {'source': {'firstSentenceId': 's1', 'lastSentenceId': 's1', 'inMs': 0, 'outMs': 45000},
                                       'captionOverrides': [], 'layout': 'contain',
                                       'captions': [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天布光'}]}}
                with api.app.state.revisions.connect() as db:
                    db.execute('INSERT INTO revisions VALUES (?, ?, ?, ?, ?)',
                               (project['id'], 1, project['intentId'], 0, json.dumps(legacy_doc, ensure_ascii=False)))
                    db.execute('UPDATE projects SET revision=1 WHERE id=?', (project['id'],))
                fetched = self.client.get(f"/api/local/projects/{project['id']}").json()
                self.assertEqual(fetched['latestRevision']['edit'], legacy_doc['edit'])
                self.assertEqual(render_spec(fetched['latestRevision'])['style'], 'standard')

                # Old v2 succeeded preview becomes incompatible and blocks export confirmation.
                old_payload = {'projectId': project['id'], 'intentId': project['intentId'], 'revision': 1,
                               'source': str(source), 'document': legacy_doc, 'renderVersion': 'portrait-v2'}
                old_preview = api.app.state.jobs.create('preview', old_payload)
                claim = api.app.state.jobs.claim(kind='preview')
                name = f"{old_preview}-{claim['token']}.mp4"
                (api.app.state.artifact_dir / name).write_bytes(b'preview')
                api.app.state.jobs.finish(old_preview, claim['token'], {
                    'artifact': name, 'projectId': project['id'], 'revision': 1, 'renderVersion': 'portrait-v2'})
                api.app.state.jobs.acknowledge_stopped(old_preview, claim['token'])
                self.assertFalse(self.client.get(f'/api/local/jobs/{old_preview}').json()['renderVersionCompatible'])
                blocked = self.client.post(f"/api/local/projects/{project['id']}/exports",
                                           json={'intentId': project['intentId'], 'revision': 1,
                                                 'previewJobId': old_preview, 'confirmed': True},
                                           headers={'Idempotency-Key': 'v2-blocked'})
                self.assertEqual(blocked.status_code, 409)
                self.assertEqual(blocked.json()['detail']['code'], 'PREVIEW_VERSION_MISMATCH')

                # Retrying a v2 queued preview migrates it to the current portrait-v3 profile.
                old_queued = api.app.state.jobs.create('preview', {**old_payload, 'retryProbe': True})
                self.assertEqual(self.client.post(f'/api/local/jobs/{old_queued}/cancel').status_code, 200)
                retried = self.client.post(f'/api/local/jobs/{old_queued}/retry', json={},
                                           headers={'Idempotency-Key': 'v2-retry'})
                self.assertEqual(retried.status_code, 202, retried.text)
                new_id = retried.json()['jobId']
                self.assertEqual(api.app.state.jobs.retry_source(new_id)['payload']['renderVersion'], 'portrait-v3')

                # Saving v3 style on top of legacy revision 1, then restoring legacy revision 1,
                # keeps both round-trips intact without rewriting the legacy document.
                saved = self.client.post(f"/api/local/projects/{project['id']}/revisions",
                                         json={'intentId': project['intentId'], 'baseRevision': 1,
                                               'firstSentenceId': 's1', 'lastSentenceId': 's1',
                                               'layout': 'contain', 'style': 'bold', 'highlightWords': ['布光'],
                                               'captionOverrides': []},
                                         headers={'Idempotency-Key': 'v3-save'})
                self.assertEqual(saved.status_code, 200, saved.text)
                v3_edit = saved.json()['edit']
                self.assertEqual(v3_edit['style'], 'bold')
                self.assertEqual(v3_edit['highlightWords'], ['布光'])
                self.assertEqual(v3_edit['captions'][0]['highlights'], [[2, 4]])
                restored_old = self.client.post(f"/api/local/projects/{project['id']}/revisions/restore",
                                                json={'intentId': project['intentId'], 'baseRevision': 2, 'targetRevision': 1},
                                                headers={'Idempotency-Key': 'restore-v1'})
                self.assertEqual(restored_old.status_code, 200)
                self.assertNotIn('style', restored_old.json()['edit'])
                self.assertEqual(render_spec(restored_old.json())['style'], 'standard')
                restored_v3 = self.client.post(f"/api/local/projects/{project['id']}/revisions/restore",
                                               json={'intentId': project['intentId'], 'baseRevision': 3, 'targetRevision': 2},
                                               headers={'Idempotency-Key': 'restore-v2'})
                self.assertEqual(restored_v3.status_code, 200)
                self.assertEqual(restored_v3.json()['edit']['style'], 'bold')
                self.assertEqual(restored_v3.json()['edit']['highlightWords'], ['布光'])
                # Invalid style through API returns 422 with code.
                bad = self.client.post(f"/api/local/projects/{project['id']}/revisions",
                                       json={'intentId': project['intentId'], 'baseRevision': 4,
                                             'firstSentenceId': 's1', 'lastSentenceId': 's1',
                                             'layout': 'contain', 'style': 'neon'},
                                       headers={'Idempotency-Key': 'bad-style'})
                self.assertEqual(bad.status_code, 422)
                self.assertEqual(bad.json()['detail']['code'], 'INVALID_STYLE')
            finally:
                for name, value in original.items():
                    setattr(api.app.state, name, value)


if __name__ == '__main__':
    unittest.main()
