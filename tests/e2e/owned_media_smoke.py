"""Run a synthetic, authenticated local media workflow using real FFmpeg."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'workers' / 'media'))

from fastapi.testclient import TestClient
from apps.api import main as api
from apps.api.instance_identity import MARKER, bind, components, verify_expected
from local_worker import cleanup_once, run_one


def run() -> dict:
    with tempfile.TemporaryDirectory(prefix='cutflow-owned-smoke-') as temp:
        root = Path(temp)
        source = root / 'source.mp4'
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=s=160x90:r=1:d=60',
                        '-f', 'lavfi', '-i', 'sine=duration=60', '-c:v', 'libx264', '-preset', 'ultrafast',
                        '-c:a', 'aac', str(source)], check=True, timeout=120)
        api.app.state.auth = api.AuthStore(root / 'auth.sqlite')
        api.app.state.uploads = api.LocalUploads(root / 'uploads')
        api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
        api.app.state.revisions = api.LocalRevisions(root / 'projects.sqlite')
        api.app.state.model = None
        api.app.state.artifact_dir = root / 'artifacts'
        api.app.state.artifact_dir.mkdir()
        api._instance_items = components(root / 'projects.sqlite', root / 'jobs.sqlite', root / 'uploads',
                                         root / 'artifacts', root / 'auth.sqlite')
        api._instance_id = bind(api._instance_items)
        api._instance_recovery_id = None
        guard = lambda: verify_expected(api._instance_items, api._instance_id, api._instance_recovery_id)
        accounts = [api.app.state.auth.create_account() for _ in range(2)]
        with TestClient(api.app) as first, TestClient(api.app) as second:
            def login(client, account):
                response = client.post('/api/local/session', headers={'X-Cutflow-Login': '1'},
                                       json={'invitation': api.app.state.auth.issue_invitation(account)})
                response.raise_for_status()
                client.headers.update({'Origin': 'http://testserver', 'X-Cutflow-CSRF': response.json()['csrfToken']})
            login(first, accounts[0])
            login(second, accounts[1])
            def call(client, method, url, **kwargs):
                response = client.request(method, url, **kwargs)
                if response.is_error:
                    raise RuntimeError(f'{method} {url}: HTTP {response.status_code}: {response.text}')
                return response.json()
            data = source.read_bytes()
            upload = call(first, 'POST', '/api/local/uploads', json={
                'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()})['id']
            call(first, 'PATCH', f'/api/local/uploads/{upload}', content=data,
                 headers={'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'})
            call(first, 'POST', f'/api/local/uploads/{upload}/finish')
            managed_source = api.app.state.uploads.completed_path(upload, accounts[0])
            sentences = [{'id': 's1', 'startMs': 0, 'endMs': 20000, 'text': '阴天的窗边布光很柔和。'}]
            plan = call(first, 'POST', '/api/local/plan', json={
                'topic': '窗边布光', 'targetSec': 30, 'requiredKeyword': '阴天', 'sentences': sentences})
            if not plan['candidates']:
                raise RuntimeError('Synthetic transcript produced no candidate')
            project = call(first, 'POST', '/api/local/projects', headers={'Idempotency-Key': 'owned-smoke-project'},
                           json={'durationMs': 60000, 'uploadId': upload, 'topic': '窗边布光', 'targetSec': 30,
                                 'requiredKeyword': '阴天', 'sentences': sentences, 'cues': sentences})
            base = f"/api/local/projects/{project['id']}"
            if second.get(base).status_code != 404 or second.get(f'/api/local/uploads/{upload}/media').status_code != 404:
                raise RuntimeError('Another account can access the project or source')
            candidate = plan['candidates'][0]
            revision = call(first, 'POST', base + '/revisions', headers={'Idempotency-Key': 'owned-smoke-revision'},
                            json={'intentId': project['intentId'], 'baseRevision': 0, 'layout': 'contain',
                                  'firstSentenceId': candidate['firstSentenceId'], 'lastSentenceId': candidate['lastSentenceId'],
                                  'captionOverrides': []})
            version = {'intentId': project['intentId'], 'revision': revision['revision']}
            def execute(job_id):
                if not run_one(api.app.state.jobs, artifact_dir=api.app.state.artifact_dir, instance_guard=guard):
                    raise RuntimeError('Worker did not claim the task')
                job = call(first, 'GET', f'/api/local/jobs/{job_id}')
                if job['state'] != 'SUCCEEDED':
                    raise RuntimeError(f"{job['kind']} failed: {job['result']}")
            preview = call(first, 'POST', base + '/previews', headers={'Idempotency-Key': 'owned-smoke-preview'}, json=version)
            call(first, 'POST', f"/api/local/jobs/{preview['jobId']}/cancel")
            retry_url = f"/api/local/jobs/{preview['jobId']}/retry"
            preview = call(first, 'POST', retry_url, headers={'Idempotency-Key': 'owned-smoke-preview-retry'}, json={})
            repeated = call(first, 'POST', retry_url, headers={'Idempotency-Key': 'owned-smoke-preview-retry-again'}, json={})
            if repeated != preview or second.post(retry_url, headers={'Idempotency-Key': 'foreign-retry'}, json={}).status_code != 404:
                raise RuntimeError('Preview retry deduplication or ownership failed')
            execute(preview['jobId'])
            export = call(first, 'POST', base + '/exports', headers={'Idempotency-Key': 'owned-smoke-export'},
                          json={**version, 'previewJobId': preview['jobId'], 'confirmed': True})
            call(first, 'POST', f"/api/local/jobs/{export['jobId']}/cancel")
            retry_url = f"/api/local/jobs/{export['jobId']}/retry"
            confirmation = {'previewJobId': preview['jobId'], 'confirmed': True}
            export = call(first, 'POST', retry_url, headers={'Idempotency-Key': 'owned-smoke-export-retry'}, json=confirmation)
            repeated = call(first, 'POST', retry_url, headers={'Idempotency-Key': 'owned-smoke-export-retry'}, json=confirmation)
            if repeated != export:
                raise RuntimeError('Export retry idempotency failed')
            execute(export['jobId'])
            media_url = f"/api/local/jobs/{export['jobId']}/media"
            media = first.get(media_url, headers={'Range': 'bytes=0-31'})
            if media.status_code != 206 or len(media.content) != 32 or second.get(media_url).status_code != 404:
                raise RuntimeError('Export access or range check failed')
            deletion = first.delete(base, headers={'X-Cutflow-Confirm': 'delete'})
            if deletion.status_code != 202 or first.get(media_url).status_code != 404:
                raise RuntimeError('Deletion did not fence media access')
            cleanup_once(api.app.state.uploads, api.app.state.jobs, api.app.state.artifact_dir, api.app.state.revisions, guard)
            receipts = call(first, 'GET', '/api/local/deletions')['deletions']
            if len(receipts) != 1 or receipts[0]['state'] != 'RESIDUAL_REVIEW':
                raise RuntimeError('Cleanup did not reach residual review')
            if second.get('/api/local/deletions').json()['deletions']:
                raise RuntimeError('Another account can access the deletion receipt')
            if (managed_source.exists() or api.app.state.jobs.get(preview['jobId']) is not None or
                    api.app.state.jobs.get(export['jobId']) is not None or
                    {path.name for path in api.app.state.artifact_dir.iterdir()} != {MARKER}):
                raise RuntimeError('Known managed files or task records remain after cleanup')
            return {'sourceDurationMs': 60000, 'candidateCount': len(plan['candidates']),
                    'previewRetry': 'SUCCEEDED', 'exportRetry': 'SUCCEEDED', 'rangeStatus': media.status_code,
                    'crossAccount': 'DENIED', 'cleanup': receipts[0]['state']}


if __name__ == '__main__':
    print(json.dumps(run(), ensure_ascii=False, indent=2))
