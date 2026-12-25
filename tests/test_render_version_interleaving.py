"""Exercise mixed-version workers and subtitle delivery using isolated databases."""
import hashlib
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from apps.api import main as api
from workers.media import local_worker as worker
from workers.media.render_profile import RENDER_VERSION
from workers.media.revision_render import render_spec, render_verified, revision_srt


class RenderVersionInterleavingTest(unittest.TestCase):
    def test_legacy_and_current_workers_share_queue_without_reusing_old_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = {name: getattr(api.app.state, name, None)
                        for name in ('uploads', 'revisions', 'jobs', 'artifact_dir')}
            api.app.state.uploads = api.LocalUploads(root / 'uploads')
            api.app.state.revisions = api.LocalRevisions(root / 'revisions.sqlite')
            api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
            api.app.state.artifact_dir = root / 'artifacts'
            api.app.state.artifact_dir.mkdir()
            process = None
            try:
                data = b'isolated test media'
                upload = api.app.state.uploads.create(len(data), hashlib.sha256(data).hexdigest())
                api.app.state.uploads.append(upload, 0, data)
                api.app.state.uploads.finish(upload)
                sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天窗边布光。'}]
                project = api.app.state.revisions.create(sentences, sentences, 45000, '阴天', upload_id=upload)
                api.app.state.revisions.save(project['id'], project['intentId'], 0, 's1', 's1', [], 'contain')
                client = TestClient(api.app)
                body = {'intentId': project['intentId'], 'revision': 1}
                preview_url = f"/api/local/projects/{project['id']}/previews"
                export_url = f"/api/local/projects/{project['id']}/exports"
                first = client.post(preview_url, json=body, headers={'Idempotency-Key': 'first'})
                self.assertEqual(first.status_code, 202, first.text)
                first_id = first.json()['jobId']

                # A separate process emulates the old worker: it ignores the new
                # payload field and returns an unversioned result after a controlled wait.
                script = r'''
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from local_jobs import LocalJobs
jobs = LocalJobs(Path(sys.argv[2]))
job = jobs.claim(kind='preview')
if not job: raise RuntimeError('no preview')
Path(sys.argv[4]).write_text(job['id'], encoding='ascii')
deadline = time.monotonic() + 20
while not Path(sys.argv[5]).exists():
    if time.monotonic() >= deadline: raise RuntimeError('release timeout')
    time.sleep(.02)
name = job['id'] + '-' + job['token'] + '.mp4'
(Path(sys.argv[3]) / name).write_bytes(b'legacy preview')
assert jobs.finish(job['id'], job['token'], {'artifact': name, 'projectId': job['payload']['projectId'], 'revision': job['payload']['revision']})
assert jobs.acknowledge_stopped(job['id'], job['token'])
'''
                claimed, release = root / 'claimed', root / 'release'
                process = subprocess.Popen([sys.executable, '-c', script, str(ROOT / 'apps' / 'api'),
                                            str(root / 'jobs.sqlite'), str(api.app.state.artifact_dir),
                                            str(claimed), str(release)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                deadline = time.monotonic() + 10
                while not claimed.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(claimed.exists(), 'legacy worker did not claim the task')
                self.assertEqual(claimed.read_text(encoding='ascii'), first_id)
                for key in ('first', 'second-tab'):
                    response = client.post(preview_url, json=body, headers={'Idempotency-Key': key})
                    self.assertEqual(response.status_code, 202, response.text)
                    self.assertEqual(response.json()['jobId'], first_id)

                # The current worker must refuse a queued old-profile task. Its
                # retry can converge on the already-running current-profile task.
                payload = api.app.state.jobs.retry_source(first_id)['payload']
                old_id = api.app.state.jobs.create('preview', {**payload, 'renderVersion': 'portrait-v2'})
                self.assertTrue(worker.run_one(api.app.state.jobs, artifact_dir=api.app.state.artifact_dir))
                self.assertEqual(api.app.state.jobs.get(old_id)['result']['code'], 'RENDER_VERSION_MISMATCH')
                retried = client.post(f'/api/local/jobs/{old_id}/retry', json={},
                                      headers={'Idempotency-Key': 'retry-old'})
                self.assertEqual(retried.status_code, 202, retried.text)
                self.assertEqual(retried.json()['jobId'], first_id)

                release.touch()
                _, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, stderr.decode('utf-8', errors='replace'))
                process = None
                old_result = client.get(f'/api/local/jobs/{first_id}').json()
                self.assertFalse(old_result['renderVersionCompatible'])
                export_body = {**body, 'previewJobId': first_id, 'confirmed': True}
                rejected = client.post(export_url, json=export_body, headers={'Idempotency-Key': 'bad-export'})
                self.assertEqual(rejected.status_code, 409)
                self.assertEqual(rejected.json()['detail']['code'], 'PREVIEW_VERSION_MISMATCH')
                self.assertEqual(client.get(f'/api/local/jobs/{first_id}/media').status_code, 200)

                def request_new_preview(key):
                    with TestClient(api.app) as another_client:
                        return another_client.post(preview_url, json=body, headers={'Idempotency-Key': key})
                with ThreadPoolExecutor(max_workers=2) as pool:
                    replacements = list(pool.map(request_new_preview, ('fresh-preview', 'fresh-tab')))
                for response in replacements:
                    self.assertEqual(response.status_code, 202, response.text)
                new_id = replacements[0].json()['jobId']
                self.assertEqual(replacements[1].json()['jobId'], new_id)
                self.assertNotEqual(new_id, first_id)
                self.assertEqual(client.get(f'/api/local/jobs/{first_id}').json()['state'], 'SUCCEEDED')
                self.assertEqual(client.get(f'/api/local/jobs/{first_id}/media').content, b'legacy preview')
                def fake_render(source, output, document, quality, **kwargs):
                    output.write_bytes(b'current preview')
                with patch.object(worker, 'render_verified', side_effect=fake_render):
                    self.assertTrue(worker.run_one(api.app.state.jobs, artifact_dir=api.app.state.artifact_dir))
                self.assertTrue(client.get(f'/api/local/jobs/{new_id}').json()['renderVersionCompatible'])
                accepted = client.post(export_url, json={**export_body, 'previewJobId': new_id},
                                       headers={'Idempotency-Key': 'good-export'})
                self.assertEqual(accepted.status_code, 202, accepted.text)
                export_id = accepted.json()['jobId']
                self.assertEqual(api.app.state.jobs.retry_source(export_id)['payload']['renderVersion'], RENDER_VERSION)
            finally:
                if process is not None:
                    process.kill()
                    process.communicate(timeout=10)
                for name, value in original.items():
                    setattr(api.app.state, name, value)

    def test_preview_export_and_srt_share_caption_times_and_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=black:s=320x180:r=30:d=2',
                            '-f', 'lavfi', '-i', 'sine=duration=2', '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
            revision = {'revision': 1, 'edit': {'source': {'inMs': 0, 'outMs': 2000}, 'layout': 'contain',
                        'style': 'bold', 'highlightWords': ['阴天'], 'captions': [
                            {'startMs': 200, 'endMs': 900, 'text': '阴天的侧光', 'highlights': [[0, 2]]},
                            {'startMs': 1100, 'endMs': 1700, 'text': '调整布光。'}]}}
            spec = render_spec(revision)
            self.assertEqual([(cue['startMs'], cue['endMs'], cue['text']) for cue in spec['cues']],
                             [(200, 900, '阴天的侧光'), (1100, 1700, '调整布光。')])
            self.assertEqual(revision_srt(revision),
                '1\n00:00:00,200 --> 00:00:00,900\n阴天的侧光\n\n2\n00:00:01,100 --> 00:00:01,700\n调整布光。\n')
            caption_bounds = {}
            for quality, width, height in (('preview', 540, 960), ('export', 1080, 1920)):
                target = root / f'{quality}.mp4'
                render_verified(source, target, revision, quality)
                for second, visible in ((.1, False), (.5, True), (1.0, False), (1.4, True), (1.9, False)):
                    frame = subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(second), '-i', str(target),
                                            '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'gray', '-'],
                                           capture_output=True, check=True).stdout
                    self.assertEqual(len(frame), width * height)
                    bright = sum(value > 100 for value in frame)
                    self.assertEqual(bright > 100, visible, (quality, second, bright))
                    if second == .5:
                        points = [(index % width, index // width) for index, value in enumerate(frame) if value > 100]
                        caption_bounds[quality] = tuple(value / scale for value, scale in (
                            (min(x for x, _ in points), width), (max(x for x, _ in points), width),
                            (min(y for _, y in points), height), (max(y for _, y in points), height)))
                        rgb = subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(second), '-i', str(target),
                                              '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
                                             capture_output=True, check=True).stdout
                        gold = sum(1 for i in range(0, len(rgb), 3)
                                   if rgb[i] > 200 and rgb[i + 1] > 150 and rgb[i + 2] < 100)
                        self.assertGreater(gold, 20, (quality, gold))
            for preview, export in zip(caption_bounds['preview'], caption_bounds['export']):
                self.assertAlmostEqual(preview, export, delta=.01)
