"""Optional local smoke test; uses real model inference and temporary media storage."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'workers' / 'media'))

from fastapi.testclient import TestClient
from apps.api import main as api
from local_worker import run_one


def run(source: Path, model: Path, topic: str, keyword: str, analysis_only: bool = False,
        expect_no_speech: bool = False) -> dict:
    if not source.is_file() or not model.is_dir():
        raise ValueError('A video file and a local model directory are required')
    with tempfile.TemporaryDirectory(prefix='cutflow-smoke-') as temp:
        root = Path(temp)
        api.app.state.uploads = api.LocalUploads(root / 'uploads')
        api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
        api.app.state.revisions = api.LocalRevisions(root / 'projects.sqlite')
        api.app.state.model = model.resolve()
        api.app.state.artifact_dir = root / 'artifacts'
        api.app.state.artifact_dir.mkdir()
        with TestClient(api.app) as client:
            def call(method: str, url: str, **kwargs):
                response = client.request(method, url, **kwargs)
                if response.is_error:
                    raise RuntimeError(f'{method} {url}: HTTP {response.status_code}: {response.text}')
                return response.json()

            digest = hashlib.sha256()
            with source.open('rb') as file:
                while chunk := file.read(4 * 1024 * 1024):
                    digest.update(chunk)
            upload = call('POST', '/api/local/uploads', json={'size': source.stat().st_size, 'sha256': digest.hexdigest()})['id']
            with source.open('rb') as file:
                offset = 0
                while chunk := file.read(4 * 1024 * 1024):
                    result = call('PATCH', f'/api/local/uploads/{upload}', content=chunk,
                                  headers={'Upload-Offset': str(offset), 'Content-Type': 'application/octet-stream'})
                    offset = result['offset']
            call('POST', f'/api/local/uploads/{upload}/finish')

            def execute(job_id: str) -> dict:
                if not run_one(api.app.state.jobs, artifact_dir=api.app.state.artifact_dir):
                    raise RuntimeError('Worker did not claim the task')
                job = call('GET', f'/api/local/jobs/{job_id}')
                if job['state'] != 'SUCCEEDED':
                    raise RuntimeError(f"{job['kind']} failed: {job['result']}")
                return job['result']

            analysis = call('POST', '/api/local/analyses', headers={'Idempotency-Key': 'smoke-analysis'},
                            json={'uploadId': upload, 'topic': topic, 'targetSec': 45, 'requiredKeyword': keyword})
            if expect_no_speech:
                if not run_one(api.app.state.jobs, artifact_dir=api.app.state.artifact_dir):
                    raise RuntimeError('Worker did not claim the task')
                job = call('GET', f"/api/local/jobs/{analysis['jobId']}")
                if job['state'] != 'FAILED' or job['result'] != {'stage': 'transcribe', 'code': 'NO_SPEECH'}:
                    raise RuntimeError(f"Expected NO_SPEECH, got {job['state']}: {job['result']}")
                return {'analysis': job['state'], 'failure': job['result']}
            result = execute(analysis['jobId'])
            sentences, candidates = result['transcript']['sentences'], result['candidates']
            if analysis_only:
                return {'sourceDurationMs': result['media']['durationMs'], 'sentenceCount': len(sentences),
                        'candidateCount': len(candidates), 'warnings': result.get('warnings', []),
                        'diagnostic': (result.get('diagnostics') or {}).get('code')}
            if not candidates:
                raise RuntimeError('No candidate: inspect the transcript and choose a matching topic/keyword')
            project = call('POST', '/api/local/projects', headers={'Idempotency-Key': 'smoke-project'},
                           json={'durationMs': result['media']['durationMs'], 'uploadId': upload, 'topic': topic,
                                 'targetSec': 45, 'requiredKeyword': keyword, 'sentences': sentences, 'cues': sentences})
            base = f"/api/local/projects/{project['id']}"
            candidate = candidates[0]
            revision = call('POST', base + '/revisions', headers={'Idempotency-Key': 'smoke-revision'},
                            json={'intentId': project['intentId'], 'baseRevision': 0, 'layout': 'contain',
                                  'firstSentenceId': candidate['firstSentenceId'], 'lastSentenceId': candidate['lastSentenceId'],
                                  'captionOverrides': []})
            version = {'intentId': project['intentId'], 'revision': revision['revision']}
            preview = call('POST', base + '/previews', headers={'Idempotency-Key': 'smoke-preview'}, json=version)
            execute(preview['jobId'])
            export = call('POST', base + '/exports', headers={'Idempotency-Key': 'smoke-export'},
                          json={**version, 'previewJobId': preview['jobId'], 'confirmed': True})
            execute(export['jobId'])
            media = client.get(f"/api/local/jobs/{export['jobId']}/media", headers={'Range': 'bytes=0-31'})
            if media.status_code != 206 or len(media.content) != 32:
                raise RuntimeError('Export range read failed')
            return {'sourceDurationMs': result['media']['durationMs'], 'sentenceCount': len(sentences),
                    'candidateCount': len(candidates), 'clipDurationMs': candidate['outMs'] - candidate['inMs'],
                    'preview': 'SUCCEEDED', 'export': 'SUCCEEDED', 'rangeStatus': media.status_code,
                    'warnings': result.get('warnings', [])}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--video', type=Path, required=True)
    parser.add_argument('--model', type=Path, required=True)
    parser.add_argument('--topic', required=True, help='Literal phrase expected in the recognized transcript')
    parser.add_argument('--keyword', default='')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--analysis-only', action='store_true',
                      help='Stop after real-model analysis; useful when a test clip intentionally has no candidates')
    mode.add_argument('--expect-no-speech', action='store_true', help='Expect the NO_SPEECH failure for a silent clip')
    args = parser.parse_args()
    print(json.dumps(run(args.video, args.model, args.topic, args.keyword, args.analysis_only, args.expect_no_speech),
                     ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
