"""Exercise invalid uploads through the local API and real ffprobe."""
import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from apps.api import main as api


class MediaRejectionTest(unittest.TestCase):
    def test_invalid_media_cannot_enter_analysis(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = {name: getattr(api.app.state, name, None) for name in ('auth', 'uploads', 'jobs', 'revisions', 'model')}
            api.app.state.auth = None
            api.app.state.uploads = api.LocalUploads(root / 'uploads')
            api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
            api.app.state.revisions = api.LocalRevisions(root / 'projects.sqlite')
            api.app.state.model = root / 'model'
            api.app.state.model.mkdir()
            try:
                no_audio, hevc = root / 'no-audio.mp4', root / 'hevc.mp4'
                subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=s=160x90:r=1:d=60',
                                '-c:v', 'libx264', str(no_audio)], check=True)
                encoders = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'], check=True, capture_output=True, text=True).stdout
                cases = [('corrupt', b'not a video', 'PROBE_FAILED'),
                         ('no-audio', no_audio.read_bytes(), 'STREAM_UNSUPPORTED')]
                if 'libx265' in encoders:
                    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=s=160x90:r=1:d=60',
                                    '-f', 'lavfi', '-i', 'sine=duration=60', '-c:v', 'libx265', '-preset', 'ultrafast',
                                    '-x265-params', 'pools=1:frame-threads=1:log-level=error', '-c:a', 'aac', str(hevc)],
                                   check=True, capture_output=True)
                    cases.append(('hevc', hevc.read_bytes(), 'CODEC_UNSUPPORTED'))
                else:
                    with self.subTest(name='hevc'):
                        self.skipTest('FFmpeg lacks the libx265 encoder required to synthesize this fixture')
                with TestClient(api.app) as client:
                    for size in (0, 1024 ** 3 + 1):
                        rejected = client.post('/api/local/uploads', json={'size': size, 'sha256': 'a' * 64})
                        self.assertEqual(rejected.status_code, 422)
                    for name, data, code in cases:
                        with self.subTest(name=name):
                            created = client.post('/api/local/uploads', json={'size': len(data),
                                                  'sha256': hashlib.sha256(data).hexdigest()})
                            self.assertEqual(created.status_code, 201, created.text)
                            upload_id = created.json()['id']
                            sent = client.patch(f'/api/local/uploads/{upload_id}', content=data,
                                                headers={'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'})
                            self.assertEqual(sent.status_code, 200, sent.text)
                            finish = client.post(f'/api/local/uploads/{upload_id}/finish')
                            self.assertEqual(finish.status_code, 422, finish.text)
                            self.assertEqual(finish.json()['detail']['code'], code)
                            self.assertTrue(finish.json()['detail']['message'])
                            analysis = client.post('/api/local/analyses', headers={'Idempotency-Key': name},
                                                   json={'uploadId': upload_id, 'topic': '灯光', 'targetSec': 45})
                            self.assertNotEqual(analysis.status_code, 202, analysis.text)
                    with api.app.state.jobs.connect() as db:
                        self.assertEqual(db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 0)
            finally:
                for name, value in original.items():
                    setattr(api.app.state, name, value)


if __name__ == '__main__':
    unittest.main()
