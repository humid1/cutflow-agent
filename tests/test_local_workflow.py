"""Integration test for local upload, task creation and media analysis wiring."""
import hashlib
import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = load('workflow_api', 'apps/api/main.py')
worker = load('workflow_worker', 'workers/media/local_worker.py')


class WorkflowTest(unittest.TestCase):
    def test_upload_queue_worker_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'sample.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=s=160x90:r=1:d=60',
                            '-f', 'lavfi', '-i', 'sine=duration=60', '-c:v', 'libx264', '-c:a', 'aac', str(source)], check=True)
            data = source.read_bytes()
            api.app.state.uploads = api.LocalUploads(root / 'uploads')
            api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
            api.app.state.model = root
            client = TestClient(api.app)
            try:
                response = client.post('/api/local/uploads', json={'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()})
                upload_id = response.json()['id']
                url = '/api/local/uploads/' + upload_id
                midpoint = len(data) // 2
                for offset, chunk in [(0, data[:midpoint]), (midpoint, data[midpoint:])]:
                    result = client.patch(url, content=chunk, headers={'Upload-Offset': str(offset), 'Content-Type': 'application/octet-stream'})
                    self.assertEqual(result.status_code, 200)
                self.assertEqual(client.post(url + '/finish').status_code, 200)
                response = client.post('/api/local/analyses', headers={'Idempotency-Key': 'workflow-test'},
                                       json={'uploadId': upload_id, 'topic': '窗边布光', 'requiredKeyword': '阴天'})
                self.assertEqual(response.status_code, 202)
                job_id = response.json()['jobId']
                fake = {'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000,
                                       'text': '阴天的窗边布光很柔和。'}]}
                with patch('analyze.transcribe', return_value=fake):
                    self.assertTrue(worker.run_one(api.app.state.jobs))
                result = client.get('/api/local/jobs/' + job_id).json()
                self.assertEqual(result['state'], 'SUCCEEDED')
                self.assertEqual(result['result']['candidates'][0]['evidenceSentenceIds'], ['s1'])
                self.assertNotIn('payload', result)
            finally:
                api.app.state.uploads = api.app.state.jobs = api.app.state.model = None
