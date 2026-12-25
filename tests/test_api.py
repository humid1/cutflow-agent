import importlib.util
import unittest
import tempfile
import hashlib
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

from fastapi.testclient import TestClient

spec = importlib.util.spec_from_file_location('cutflow_api', Path(__file__).resolve().parents[1] / 'apps/api/main.py')
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(api.app)
        self.data = {'topic': '窗边布光', 'requiredKeyword': '阴天', 'targetSec': 45,
                     'sentences': [{'id': 's1', 'startMs': 0, 'endMs': 45000,
                                    'text': '阴天的窗边布光很柔和。'}]}

    def test_external_srt_endpoint_matches_saved_revision_and_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api.app.state.revisions = api.LocalRevisions(root / 'projects.sqlite')
            api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
            api.app.state.uploads = api.LocalUploads(root / 'uploads')
            api.app.state.artifact_dir = root / 'artifacts'
            try:
                cues = [{'id': 'c1', 'startMs': 2000, 'endMs': 12000, 'text': '测光'},
                        {'id': 'c2', 'startMs': 22000, 'endMs': 32000, 'text': '窗边布光'}]
                project = api.app.state.revisions.create(
                    [{'id': 's1', 'startMs': 0, 'endMs': 22000, 'text': '阴天'},
                     {'id': 's2', 'startMs': 22000, 'endMs': 42000, 'text': '窗边'}],
                    cues, 45000, '阴天')
                pid = project['id']
                url = f'/api/local/projects/{pid}/revisions'
                self.assertEqual(self.client.get(f'{url}/1/subtitles.srt').status_code, 404)
                saved = self.client.post(url, json={
                    'intentId': project['intentId'], 'baseRevision': 0,
                    'firstSentenceId': 's1', 'lastSentenceId': 's2', 'layout': 'contain',
                    'captionOverrides': [{'cueId': 'c1', 'text': '侧光 & <重点>'}]},
                    headers={'Idempotency-Key': 'srt-save'})
                self.assertEqual(saved.status_code, 200, saved.text)
                response = self.client.get(f'{url}/1/subtitles.srt')
                self.assertEqual(response.status_code, 200)
                self.assertIn('text/srt', response.headers['content-type'])
                self.assertEqual(response.headers['cache-control'], 'no-store')
                self.assertIn('filename="cutflow-v1.srt"', response.headers['content-disposition'])
                body = response.content.decode('utf-8')
                self.assertEqual(
                    body,
                    '1\n00:00:02,000 --> 00:00:12,000\n侧光 &amp; &lt;重点&gt;\n\n'
                    '2\n00:00:22,000 --> 00:00:32,000\n窗边布光\n')
                # Unsaved edits on later versions do not change version 1 SRT.
                self.assertEqual(self.client.get(f'{url}/1/subtitles.srt').text, body)
                self.assertEqual(self.client.get(f'{url}/999/subtitles.srt').status_code, 404)
                deleted = self.client.delete(f'/api/local/projects/{pid}', headers={'X-Cutflow-Confirm': 'delete'})
                self.assertEqual(deleted.status_code, 202)
                self.assertEqual(self.client.get(f'{url}/1/subtitles.srt').status_code, 404)
            finally:
                api.app.state.revisions = api.app.state.jobs = api.app.state.uploads = None
                api.app.state.artifact_dir = None

    def test_trace_id_is_returned_for_success_errors_and_validation(self):
        ok = self.client.get('/health')
        trace = ok.headers.get('X-Trace-Id')
        self.assertRegex(trace, r'^[0-9a-f]{32}$')
        missing = self.client.get('/api/local/revisions/' + 'a' * 32)
        self.assertIn(missing.status_code, (404, 405))
        missing_trace = missing.headers.get('X-Trace-Id')
        self.assertRegex(missing_trace, r'^[0-9a-f]{32}$')
        if isinstance(missing.json().get('detail'), dict):
            self.assertEqual(missing.json()['detail']['traceId'], missing_trace)
        validation = self.client.post('/api/local/plan', json={})
        self.assertEqual(validation.status_code, 422)
        detail = validation.json()['detail']
        self.assertEqual(detail['code'], 'VALIDATION_ERROR')
        self.assertIsInstance(detail['errors'], list)
        self.assertEqual(detail['traceId'], validation.headers['X-Trace-Id'])
        unknown = self.client.get('/api/local/projects')
        self.assertRegex(unknown.headers.get('X-Trace-Id'), r'^[0-9a-f]{32}$')

    def test_returns_source_grounded_candidates(self):
        response = self.client.post('/api/local/plan', json=self.data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['candidates'][0]['evidenceSentenceIds'], ['s1'])

    def test_evidence_ids_follow_source_order_and_are_deduplicated(self):
        self.data['topic'] = '窗边'
        self.data['sentences'] = [
            {'id': 'a', 'startMs': 0, 'endMs': 15000, 'text': '阴天的窗边。'},
            {'id': 'b', 'startMs': 15000, 'endMs': 30000, 'text': '阴天。'},
            {'id': 'c', 'startMs': 30000, 'endMs': 45000, 'text': '窗边。'},
        ]
        response = self.client.post('/api/local/plan', json=self.data)
        self.assertEqual(response.status_code, 200)
        candidate = response.json()['candidates'][0]
        self.assertEqual(candidate['evidenceSentenceIds'], ['a', 'b', 'c'])
        self.assertEqual(candidate['topicEvidenceSentenceIds'], ['a', 'c'])
        self.assertEqual(candidate['keywordEvidenceSentenceIds'], ['a', 'b'])
        self.assertEqual(candidate['topicMatch'], 'exact')

    def test_missing_keyword_and_invalid_time(self):
        self.data['requiredKeyword'] = '晴天'
        empty = self.client.post('/api/local/plan', json=self.data).json()
        self.assertEqual(empty['candidates'], [])
        self.assertEqual(empty['diagnostics']['code'], 'KEYWORD_NOT_FOUND')
        self.data['sentences'][0]['endMs'] = 0
        self.assertEqual(self.client.post('/api/local/plan', json=self.data).status_code, 422)

    def test_partial_topic_clues_are_labeled_and_do_not_relax_required_words(self):
        self.data['sentences'][0]['text'] = '阴天在窗边的布光很柔和。'
        response = self.client.post('/api/local/plan', json=self.data)
        self.assertEqual(response.status_code, 200)
        candidate = response.json()['candidates'][0]
        self.assertEqual(candidate['matchedTopicClues'], ['窗边', '布光'])
        self.assertEqual(candidate['evidenceSentenceIds'], ['s1'])
        self.assertEqual(candidate['topicEvidenceSentenceIds'], ['s1'])
        self.assertEqual(candidate['keywordEvidenceSentenceIds'], ['s1'])
        self.assertEqual(candidate['topicMatch'], 'clues')
        self.assertIn('回听核对', candidate['warnings'][0])
        self.data['requiredKeyword'] = '晴天'
        self.assertEqual(self.client.post('/api/local/plan', json=self.data).json()['candidates'], [])

    def test_model_reranking_requires_opt_in_and_falls_back_on_invalid_order(self):
        self.data['sentences'] = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天的窗边布光。'},
                                  {'id': 's2', 'startMs': 50000, 'endMs': 95000, 'text': '阴天的窗边布光。'}]
        ranker = SimpleNamespace(rank=lambda request: [item['id'] for item in reversed(request['windows'])])
        with patch.object(api, 'configured_reranker', return_value=ranker) as configured:
            rules = self.client.post('/api/local/plan', json=self.data).json()
            configured.assert_not_called()
            self.assertEqual(rules['ranking']['mode'], 'rules')
            result = self.client.post('/api/local/plan', json={**self.data, 'useLocalModel': True}).json()
            self.assertEqual(result['ranking']['mode'], 'model')
            self.assertEqual([item['firstSentenceId'] for item in result['candidates']], ['s2', 's1'])
        with patch.object(api, 'configured_reranker', return_value=SimpleNamespace(rank=lambda _: ['invented'])):
            result = self.client.post('/api/local/plan', json={**self.data, 'useLocalModel': True}).json()
            self.assertEqual(result['ranking']['mode'], 'rules_fallback')
            self.assertEqual(result['candidates'], rules['candidates'])

    def test_missing_model_configuration_reports_rule_fallback(self):
        self.data['sentences'] = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天的窗边布光。'},
                                  {'id': 's2', 'startMs': 50000, 'endMs': 95000, 'text': '阴天的窗边布光。'}]
        with patch.object(api, 'configured_reranker', return_value=None):
            self.assertFalse(self.client.get('/api/local/capabilities').json()['rerankConfigured'])
            result = self.client.post('/api/local/plan', json={**self.data, 'useLocalModel': True}).json()
        self.assertEqual(result['ranking']['mode'], 'rules_fallback')

    def test_model_reranks_distinct_source_windows_with_required_keyword(self):
        self.data['sentences'] = [{'id': f's{i}', 'startMs': i * 5000, 'endMs': (i + 1) * 5000,
                                   'text': '阴天的窗边布光。'} for i in range(15)]
        seen = []
        def rank(request):
            seen.extend(request['windows'])
            return [window['id'] for window in reversed(request['windows'])]
        with patch.object(api, 'configured_reranker', return_value=SimpleNamespace(rank=rank)):
            response = self.client.post('/api/local/plan', json={**self.data, 'useLocalModel': True})
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result['ranking']['mode'], 'model')
        self.assertGreater(len(seen), 1)
        self.assertTrue(all(any('阴天' in sentence['text'] for sentence in window['sentences']) for window in seen))
        self.assertTrue(all(candidate['evidenceSentenceIds'] for candidate in result['candidates']))
        for index, window in enumerate(seen):
            first, last = window['sentences'][0]['id'], window['sentences'][-1]['id']
            start, end = int(first[1:]) * 5000, (int(last[1:]) + 1) * 5000
            for earlier in seen[:index]:
                earlier_start = int(earlier['sentences'][0]['id'][1:]) * 5000
                earlier_end = (int(earlier['sentences'][-1]['id'][1:]) + 1) * 5000
                intersection = max(0, min(end, earlier_end) - max(start, earlier_start))
                self.assertLessEqual(intersection / (max(end, earlier_end) - min(start, earlier_start)), .60)

    def test_similar_speech_is_not_accepted_as_required_keyword(self):
        self.data['sentences'][0]['text'] = '银天的窗边布光很柔和。'
        response = self.client.post('/api/local/plan', json=self.data).json()
        self.assertEqual(response['candidates'], [])
        self.assertEqual(response['diagnostics']['suggestions'][0]['sentenceId'], 's1')
        edit = {'durationMs': 45000, 'firstSentenceId': 's1', 'lastSentenceId': 's1',
                'requiredKeyword': '阴天', 'sentences': self.data['sentences'], 'cues': self.data['sentences']}
        validation = self.client.post('/api/local/edit/validate', json=edit)
        self.assertEqual(validation.status_code, 422)
        self.assertEqual(validation.json()['detail']['code'], 'KEYWORD_MISSING')

    def test_edit_validation_preserves_original_keyword_and_projects_captions(self):
        request = {'durationMs': 60000, 'firstSentenceId': 's1', 'lastSentenceId': 's2',
                   'requiredKeyword': '阴天', 'layout': 'contain',
                   'sentences': [{'id': 's1', 'startMs': 10000, 'endMs': 30000, 'text': '阴天。'},
                                 {'id': 's2', 'startMs': 30000, 'endMs': 55000, 'text': '侧光。'}],
                   'cues': [{'id': 'c1', 'startMs': 30000, 'endMs': 32000, 'text': '测光'}],
                   'captionOverrides': [{'cueId': 'c1', 'text': '侧光'}]}
        response = self.client.post('/api/local/edit/validate', json=request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['captions'][0]['startMs'], 20000)
        self.assertEqual(response.json()['captions'][0]['text'], '侧光')
        request['firstSentenceId'] = 's2'
        request['captionOverrides'][0]['text'] = '阴天'
        response = self.client.post('/api/local/edit/validate', json=request)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()['detail']['code'], 'KEYWORD_MISSING')

    def test_keyword_check_matches_save_rules_and_rejects_invalid_range(self):
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 20000, 'text': '阴天与 Straße。'},
                     {'id': 's2', 'startMs': 20000, 'endMs': 40000, 'text': '窗边布光。'}]
        body = {'firstSentenceId': 's1', 'lastSentenceId': 's1', 'requiredKeyword': 'STRASSE', 'sentences': sentences}
        response = self.client.post('/api/local/edit/keyword-check', json=body)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'matched': True})
        body.update(firstSentenceId='s2', lastSentenceId='s2', requiredKeyword='阴天')
        self.assertEqual(self.client.post('/api/local/edit/keyword-check', json=body).json(), {'matched': False})
        body.update(firstSentenceId='s2', lastSentenceId='s1')
        self.assertEqual(self.client.post('/api/local/edit/keyword-check', json=body).status_code, 422)
        body.update(firstSentenceId='missing', lastSentenceId='s2')
        self.assertEqual(self.client.post('/api/local/edit/keyword-check', json=body).status_code, 422)

    def test_keyword_precheck_agrees_with_edit_validation(self):
        cases = [('Straße', 'STRASSE', True), ('Ａ Ｂ', 'ab', True),
                 ('阴天窗边', '晴天', False), ('阴天', ' \t ', True), ('窗边', '', True)]
        for text, keyword, expected in cases:
            with self.subTest(text=text, keyword=keyword):
                sentences = [{'id': 's1', 'startMs': 0, 'endMs': 20000, 'text': text}]
                check = {'firstSentenceId': 's1', 'lastSentenceId': 's1',
                         'requiredKeyword': keyword, 'sentences': sentences}
                preview = self.client.post('/api/local/edit/keyword-check', json=check)
                validation = self.client.post('/api/local/edit/validate', json={**check, 'durationMs': 20000, 'cues': sentences})
                self.assertEqual(preview.status_code, 200)
                self.assertEqual(preview.json()['matched'], expected)
                self.assertEqual(validation.status_code, 200 if expected else 422)
                if not expected:
                    self.assertEqual(validation.json()['detail']['code'], 'KEYWORD_MISSING')

    def test_edit_validation_rejects_duplicate_cue_ids(self):
        cue = {'id': 'c1', 'startMs': 0, 'endMs': 1000, 'text': '阴天'}
        request = {'durationMs': 45000, 'firstSentenceId': 's1', 'lastSentenceId': 's1',
                   'sentences': self.data['sentences'], 'cues': [cue, cue]}
        response = self.client.post('/api/local/edit/validate', json=request)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()['detail']['code'], 'INVALID_CUE')

    def test_local_revision_save_retry_and_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            api.app.state.revisions = api.LocalRevisions(Path(tmp) / 'local.sqlite')
            try:
                project = self.client.post('/api/local/projects', json={
                    'durationMs': 45000, 'requiredKeyword': '阴天', 'sentences': self.data['sentences'],
                    'cues': [{'id': 'c1', 'startMs': 0, 'endMs': 1000, 'text': '阴天'}]},
                    headers={'Idempotency-Key': 'project-1'}).json()
                url = f"/api/local/projects/{project['id']}/revisions"
                body = {'intentId': project['intentId'], 'baseRevision': 0,
                        'firstSentenceId': 's1', 'lastSentenceId': 's1'}
                first = self.client.post(url, json=body, headers={'Idempotency-Key': 'request-1'})
                retry = self.client.post(url, json=body, headers={'Idempotency-Key': 'request-1'})
                self.assertEqual(first.status_code, 200)
                self.assertEqual(retry.json(), first.json())
                self.assertEqual(self.client.get(url + '/1').json(), first.json())
                restored = self.client.get(f"/api/local/projects/{project['id']}")
                self.assertEqual(restored.status_code, 200)
                self.assertEqual(restored.json()['latestRevision'], first.json())
                self.assertEqual(restored.json()['sentences'], self.data['sentences'])
                body['layout'] = 'cover'
                self.assertEqual(self.client.post(url, json=body, headers={'Idempotency-Key': 'request-1'}).status_code, 409)
                self.assertEqual(self.client.post(url, json=body, headers={'Idempotency-Key': 'request-2'}).json()['detail']['code'], 'REVISION_CONFLICT')
            finally:
                api.app.state.revisions = None

    def test_project_creation_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            api.app.state.revisions = api.LocalRevisions(Path(tmp) / 'local.sqlite')
            try:
                data = {'durationMs': 45000, 'sentences': self.data['sentences'], 'cues': [], 'topic': '窗边布光', 'targetSec': 60}
                headers = {'Idempotency-Key': 'project-retry'}
                first = self.client.post('/api/local/projects', json=data, headers=headers)
                second = self.client.post('/api/local/projects', json=data, headers=headers)
                self.assertEqual(first.status_code, 201)
                self.assertEqual(first.json(), second.json())
                restored = self.client.get(f"/api/local/projects/{first.json()['id']}").json()
                self.assertEqual((restored['topic'], restored['targetSec']), ('窗边布光', 60))
                data['requiredKeyword'] = '阴天'
                self.assertEqual(self.client.post('/api/local/projects', json=data, headers=headers).status_code, 409)
            finally:
                api.app.state.revisions = None

    def test_local_upload_resume_offset_and_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            api.app.state.uploads = api.LocalUploads(Path(tmp))
            try:
                data = b'video example'
                result = self.client.post('/api/local/uploads', json={'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()})
                self.assertEqual(result.status_code, 201)
                url = '/api/local/uploads/' + result.json()['id']
                headers = {'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'}
                self.assertEqual(self.client.patch(url, headers=headers, content=data[:5]).json()['offset'], 5)
                self.assertEqual(self.client.patch(url, headers=headers, content=data[:5]).status_code, 409)
                self.assertEqual(self.client.get(url).json()['offset'], 5)
                headers['Upload-Offset'] = '5'
                self.assertEqual(self.client.patch(url, headers=headers, content=data[5:]).status_code, 200)
                with patch.object(api, 'probe_media', return_value={'durationMs': 60000}):
                    self.assertEqual(self.client.post(url + '/finish').json()['media']['durationMs'], 60000)
                self.assertEqual(self.client.delete(url).status_code, 409)
            finally:
                api.app.state.uploads = None

    def test_corrupt_upload_does_not_become_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            api.app.state.uploads = api.LocalUploads(Path(tmp))
            try:
                data = b'not a video'
                created = self.client.post('/api/local/uploads', json={'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}).json()
                url = '/api/local/uploads/' + created['id']
                self.client.patch(url, content=data, headers={'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'})
                result = self.client.post(url + '/finish')
                self.assertEqual(result.status_code, 422)
                self.assertEqual(result.json()['detail']['code'], 'PROBE_FAILED')
                self.assertEqual(self.client.get(url).json()['state'], 'OPEN')
                self.assertEqual(self.client.delete(url).status_code, 204)
            finally:
                api.app.state.uploads = None

    def test_upload_creation_retry_returns_current_offset(self):
        with tempfile.TemporaryDirectory() as tmp:
            api.app.state.uploads = api.LocalUploads(Path(tmp))
            try:
                data = b'example video'
                body = {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
                headers = {'Idempotency-Key': 'upload-create-1'}
                first = self.client.post('/api/local/uploads', json=body, headers=headers).json()
                self.client.patch('/api/local/uploads/' + first['id'], content=data[:5],
                                  headers={'Upload-Offset': '0', 'Content-Type': 'application/octet-stream'})
                second = self.client.post('/api/local/uploads', json=body, headers=headers)
                self.assertEqual(second.json(), {'id': first['id'], 'offset': 5})
                body['size'] += 1
                self.assertEqual(self.client.post('/api/local/uploads', json=body, headers=headers).status_code, 409)
            finally:
                api.app.state.uploads = None

    def test_analysis_requires_complete_upload_and_reuses_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api.app.state.uploads = api.LocalUploads(root / 'uploads')
            api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
            api.app.state.model = root
            try:
                data = b'test video'
                upload = api.app.state.uploads.create(len(data), hashlib.sha256(data).hexdigest())
                body = {'uploadId': upload, 'topic': '窗边布光', 'requiredKeyword': '阴天'}
                headers = {'Idempotency-Key': 'analysis-1'}
                self.assertEqual(self.client.post('/api/local/analyses', json=body, headers=headers).status_code, 409)
                api.app.state.uploads.append(upload, 0, data)
                api.app.state.uploads.finish(upload)
                first = self.client.post('/api/local/analyses', json=body, headers=headers)
                retry = self.client.post('/api/local/analyses', json=body, headers=headers)
                self.assertEqual(first.status_code, 202)
                self.assertEqual(first.json(), retry.json())
                job_id = first.json()['jobId']
                job = self.client.get('/api/local/jobs/' + job_id).json()
                self.assertEqual(job['state'], 'QUEUED')
                self.assertEqual(job['context'], {'uploadId': upload, 'topic': '窗边布光',
                                                   'requiredKeyword': '阴天', 'targetSec': 45})
                self.assertNotIn('source', str(job))
                self.assertNotIn('model', str(job))
                body['topic'] = '其他'
                self.assertEqual(self.client.post('/api/local/analyses', json=body, headers=headers).status_code, 409)
                self.assertEqual(self.client.post('/api/local/jobs/' + job_id + '/cancel').json()['state'], 'CANCELLED')
            finally:
                api.app.state.uploads = api.app.state.jobs = api.app.state.model = None

    def test_project_binds_only_completed_upload_and_checks_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api.app.state.uploads = api.LocalUploads(root / 'uploads')
            api.app.state.revisions = api.LocalRevisions(root / 'revisions.sqlite')
            try:
                data = b'video'
                upload = api.app.state.uploads.create(len(data), hashlib.sha256(data).hexdigest())
                body = {'durationMs': 45000, 'sentences': self.data['sentences'], 'cues': [], 'uploadId': upload}
                headers = {'Idempotency-Key': 'project-bound'}
                self.assertEqual(self.client.post('/api/local/projects', json=body, headers=headers).status_code, 409)
                api.app.state.uploads.append(upload, 0, data)
                api.app.state.uploads.finish(upload)
                with patch.object(api, 'probe_media', return_value={'durationMs': 40000}):
                    self.assertEqual(self.client.post('/api/local/projects', json=body, headers=headers).status_code, 422)
                with patch.object(api, 'probe_media', return_value={'durationMs': 60000}):
                    response = self.client.post('/api/local/projects', json=body, headers=headers)
                self.assertEqual(response.status_code, 201)
                project = self.client.get('/api/local/projects/' + response.json()['id']).json()
                self.assertEqual(project['uploadId'], upload)
            finally:
                api.app.state.uploads = api.app.state.revisions = None

    def test_preview_requires_bound_current_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api.app.state.uploads = api.LocalUploads(root / 'uploads')
            api.app.state.revisions = api.LocalRevisions(root / 'revisions.sqlite')
            api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
            try:
                data = b'sample'
                upload = api.app.state.uploads.create(len(data), hashlib.sha256(data).hexdigest())
                api.app.state.uploads.append(upload, 0, data)
                api.app.state.uploads.finish(upload)
                project = api.app.state.revisions.create(self.data['sentences'], [], 45000, '阴天', upload_id=upload)
                api.app.state.revisions.save(project['id'], project['intentId'], 0, 's1', 's1', [], 'contain')
                url = f"/api/local/projects/{project['id']}/previews"
                body = {'intentId': project['intentId'], 'revision': 1}
                headers = {'Idempotency-Key': 'preview-1'}
                response = self.client.post(url, json=body, headers=headers)
                self.assertEqual(response.status_code, 202)
                job_response = self.client.get(f"/api/local/jobs/{response.json()['jobId']}")
                self.assertEqual(job_response.status_code, 200)
                self.assertEqual(job_response.json()['traceId'], response.headers['X-Trace-Id'])
                self.assertEqual(self.client.post(url, json=body, headers=headers).json(), response.json())
                claim = api.app.state.jobs.claim(kind='preview')
                self.assertEqual(claim['payload']['source'], str(api.app.state.uploads.completed_path(upload)))
                self.assertEqual(claim['payload']['document']['revision'], 1)
                api.app.state.revisions.save(project['id'], project['intentId'], 1, 's1', 's1', [], 'cover')
                self.assertEqual(self.client.post(url, json=body, headers=headers).json()['detail']['code'], 'REVISION_CONFLICT')
                unbound = api.app.state.revisions.create(self.data['sentences'], [], 45000, '阴天')
                api.app.state.revisions.save(unbound['id'], unbound['intentId'], 0, 's1', 's1', [], 'contain')
                unbound_url = f"/api/local/projects/{unbound['id']}/previews"
                self.assertEqual(self.client.post(unbound_url, json={'intentId': unbound['intentId'], 'revision': 1}, headers={'Idempotency-Key': 'no-asset'}).json()['detail']['code'], 'UPLOAD_REQUIRED')
            finally:
                api.app.state.uploads = api.app.state.revisions = api.app.state.jobs = None

    def test_preview_media_requires_success_and_supports_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
            api.app.state.artifact_dir = root / 'artifacts'
            api.app.state.artifact_dir.mkdir()
            try:
                job_id = api.app.state.jobs.create('preview', {})
                url = '/api/local/jobs/' + job_id + '/media'
                self.assertEqual(self.client.get(url).status_code, 404)
                claim = api.app.state.jobs.claim(kind='preview')
                name = f"{job_id}-{claim['token']}.mp4"
                (api.app.state.artifact_dir / name).write_bytes(b'0123456789')
                api.app.state.jobs.finish(job_id, claim['token'], {'artifact': name})
                response = self.client.get(url, headers={'Range': 'bytes=2-5'})
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.content, b'2345')
                self.assertEqual(response.headers['content-range'], 'bytes 2-5/10')
                (api.app.state.artifact_dir / name).unlink()
                self.assertEqual(self.client.get(url).status_code, 404)
            finally:
                api.app.state.jobs = api.app.state.artifact_dir = None

    def test_deleting_projects_fences_jobs_and_retires_only_unshared_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api.app.state.uploads = api.LocalUploads(root / 'uploads')
            api.app.state.revisions = api.LocalRevisions(root / 'projects.sqlite')
            api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
            api.app.state.artifact_dir = root / 'artifacts'
            api.app.state.artifact_dir.mkdir()
            api.app.state.model = root
            try:
                data = b'0123456789'
                digest = hashlib.sha256(data).hexdigest()
                upload = api.app.state.uploads.create(len(data), digest, request_key='upload-key')
                api.app.state.uploads.append(upload, 0, data)
                api.app.state.uploads.finish(upload)
                first = api.app.state.revisions.create(self.data['sentences'], [], 45000, '', upload_id=upload)
                second = api.app.state.revisions.create(self.data['sentences'], [], 45000, '', upload_id=upload)
                jobs = []
                for project in (first, second):
                    job_id = api.app.state.jobs.create('preview', {'projectId': project['id']})
                    claim = api.app.state.jobs.claim(kind='preview')
                    name = f"{job_id}-{claim['token']}.mp4"
                    (api.app.state.artifact_dir / name).write_bytes(b'preview')
                    self.assertTrue(api.app.state.jobs.finish(job_id, claim['token'], {'artifact': name, 'projectId': project['id']}))
                    jobs.append(job_id)
                analysis = api.app.state.jobs.create('analyze', {'uploadId': upload, 'topic': '主题'})
                self.assertTrue(api.app.state.revisions.begin_deletion(first['id']))
                self.assertEqual(self.client.get(f'/api/local/jobs/{jobs[0]}').status_code, 404)
                self.assertEqual(self.client.get(f'/api/local/jobs/{jobs[0]}/media').status_code, 404)
                self.assertEqual(self.client.post(f'/api/local/jobs/{jobs[0]}/cancel').status_code, 404)
                self.assertEqual(self.client.get(f'/api/local/jobs/{jobs[1]}/media').status_code, 200)
                self.assertEqual(self.client.get(f'/api/local/uploads/{upload}/media').status_code, 200)
                self.assertEqual(self.client.get(f'/api/local/jobs/{analysis}').status_code, 200)
                self.assertTrue(api.app.state.revisions.begin_deletion(second['id']))
                self.assertEqual(self.client.get(f'/api/local/jobs/{jobs[1]}/media').status_code, 404)
                self.assertEqual(self.client.get(f'/api/local/uploads/{upload}').status_code, 404)
                self.assertEqual(self.client.get(f'/api/local/uploads/{upload}/media').status_code, 404)
                self.assertEqual(self.client.get(f'/api/local/jobs/{analysis}').status_code, 404)
                self.assertEqual(self.client.post(f'/api/local/jobs/{analysis}/cancel').status_code, 404)
                self.assertEqual(self.client.post('/api/local/uploads', json={'size': len(data), 'sha256': digest},
                                                  headers={'Idempotency-Key': 'upload-key'}).status_code, 404)
                self.assertEqual(self.client.post('/api/local/analyses', json={'uploadId': upload, 'topic': '主题'},
                                                  headers={'Idempotency-Key': 'new-analysis'}).status_code, 409)
                body = {'durationMs': 45000, 'sentences': self.data['sentences'], 'cues': [], 'uploadId': upload}
                with patch.object(api, 'probe_media', return_value={'durationMs': 60000}) as probe:
                    response = self.client.post('/api/local/projects', json=body, headers={'Idempotency-Key': 'new-project'})
                probe.assert_not_called()
                self.assertEqual(response.status_code, 404)
            finally:
                api.app.state.uploads = api.app.state.revisions = api.app.state.jobs = None
                api.app.state.artifact_dir = api.app.state.model = None

    def test_original_media_requires_completed_upload_and_supports_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            api.app.state.uploads = api.LocalUploads(Path(tmp) / 'uploads')
            try:
                data = b'0123456789'
                upload = api.app.state.uploads.create(len(data), hashlib.sha256(data).hexdigest())
                url = f'/api/local/uploads/{upload}/media'
                api.app.state.uploads.append(upload, 0, data)
                self.assertEqual(self.client.get(url).status_code, 404)
                api.app.state.uploads.finish(upload)
                response = self.client.get(url, headers={'Range': 'bytes=2-5'})
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.content, b'2345')
                self.assertEqual(response.headers['cache-control'], 'no-store')
                api.app.state.uploads.completed_path(upload).unlink()
                self.assertEqual(self.client.get(url).status_code, 404)
                self.assertEqual(self.client.get('/api/local/uploads/invalid/media').status_code, 404)
            finally:
                api.app.state.uploads = None

    def test_cancel_media_job_fences_running_worker_and_reports_finished_race(self):
        with tempfile.TemporaryDirectory() as tmp:
            api.app.state.jobs = api.LocalJobs(Path(tmp) / 'jobs.sqlite')
            try:
                preview = api.app.state.jobs.create('preview', {})
                claim = api.app.state.jobs.claim(kind='preview')
                self.assertEqual(self.client.post(f'/api/local/jobs/{preview}/cancel').json()['state'], 'CANCELLED')
                self.assertFalse(api.app.state.jobs.finish(preview, claim['token'], {'artifact': 'late'}))
                self.assertEqual(self.client.get(f'/api/local/jobs/{preview}').json()['state'], 'CANCELLED')
                self.assertEqual(self.client.post(f'/api/local/jobs/{preview}/cancel').status_code, 409)
                export = api.app.state.jobs.create('export', {})
                claim = api.app.state.jobs.claim(kind='export')
                self.assertTrue(api.app.state.jobs.finish(export, claim['token'], {}))
                self.assertEqual(self.client.post(f'/api/local/jobs/{export}/cancel').status_code, 409)
                self.assertEqual(self.client.get(f'/api/local/jobs/{export}').json()['state'], 'SUCCEEDED')
            finally:
                api.app.state.jobs = None

    def test_export_requires_confirmed_current_preview_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api.app.state.uploads = api.LocalUploads(root / 'uploads')
            api.app.state.revisions = api.LocalRevisions(root / 'revisions.sqlite')
            api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
            api.app.state.artifact_dir = root / 'artifacts'
            api.app.state.artifact_dir.mkdir()
            try:
                data = b'sample'
                upload = api.app.state.uploads.create(len(data), hashlib.sha256(data).hexdigest())
                api.app.state.uploads.append(upload, 0, data)
                api.app.state.uploads.finish(upload)
                project = api.app.state.revisions.create(self.data['sentences'], [], 45000, '阴天', upload_id=upload)
                api.app.state.revisions.save(project['id'], project['intentId'], 0, 's1', 's1', [], 'contain')
                preview = api.app.state.jobs.create('preview', {})
                claim = api.app.state.jobs.claim(kind='preview')
                name = f"{preview}-{claim['token']}.mp4"
                (api.app.state.artifact_dir / name).write_bytes(b'preview')
                api.app.state.jobs.finish(preview, claim['token'], {'artifact': name, 'projectId': project['id'], 'revision': 1, 'renderVersion': api.RENDER_VERSION})
                url = f"/api/local/projects/{project['id']}/exports"
                body = {'intentId': project['intentId'], 'revision': 1, 'previewJobId': preview, 'confirmed': False}
                self.assertEqual(self.client.post(url, json=body, headers={'Idempotency-Key': 'no'}).status_code, 422)
                body['confirmed'] = True
                first = self.client.post(url, json=body, headers={'Idempotency-Key': 'one'})
                second = self.client.post(url, json=body, headers={'Idempotency-Key': 'two'})
                self.assertEqual(first.status_code, 202)
                self.assertEqual(first.json(), second.json())
                export = first.json()['jobId']
                claim = api.app.state.jobs.claim(kind='export')
                export_name = f"{export}-{claim['token']}.mp4"
                export_path = api.app.state.artifact_dir / export_name
                export_path.write_bytes(b'export')
                api.app.state.jobs.finish(export, claim['token'], {'artifact': export_name, 'renderVersion': api.RENDER_VERSION})
                self.assertEqual(self.client.post(url, json=body, headers={'Idempotency-Key': 'existing'}).json()['jobId'], export)
                export_path.unlink()
                self.assertEqual(self.client.post(url, json=body, headers={'Idempotency-Key': 'one'}).json()['jobId'], export)
                self.assertEqual(api.app.state.jobs.get(export)['result']['stage'], 'artifact_missing')
                blocked = self.client.post(url, json=body, headers={'Idempotency-Key': 'replacement'})
                self.assertEqual(blocked.status_code, 409)
                self.assertEqual(blocked.json()['detail']['code'], 'EXECUTION_NOT_STOPPED')
                self.assertTrue(api.app.state.jobs.acknowledge_stopped(export, claim['token']))
                replacement = self.client.post(url, json=body, headers={'Idempotency-Key': 'replacement'}).json()['jobId']
                self.assertNotEqual(export, replacement)
                self.assertEqual(self.client.post(url, json=body, headers={'Idempotency-Key': 'another'}).json()['jobId'], replacement)
                api.app.state.revisions.save(project['id'], project['intentId'], 1, 's1', 's1', [], 'cover')
                self.assertEqual(self.client.post(url, json=body, headers={'Idempotency-Key': 'three'}).status_code, 409)
            finally:
                api.app.state.uploads = api.app.state.revisions = api.app.state.jobs = api.app.state.artifact_dir = None

    def test_render_version_blocks_stale_previews_and_migrates_old_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api.app.state.uploads = api.LocalUploads(root / 'uploads')
            api.app.state.revisions = api.LocalRevisions(root / 'revisions.sqlite')
            api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
            api.app.state.artifact_dir = root / 'artifacts'
            api.app.state.artifact_dir.mkdir()
            try:
                data = b'sample'
                upload = api.app.state.uploads.create(len(data), hashlib.sha256(data).hexdigest())
                api.app.state.uploads.append(upload, 0, data)
                api.app.state.uploads.finish(upload)
                project = api.app.state.revisions.create(self.data['sentences'], [], 45000, '阴天', upload_id=upload)
                api.app.state.revisions.save(project['id'], project['intentId'], 0, 's1', 's1', [], 'contain')
                document = api.app.state.revisions.get(project['id'], 1)
                old_payload = {'projectId': project['id'], 'intentId': project['intentId'], 'revision': 1,
                               'source': str(api.app.state.uploads.completed_path(upload)), 'document': document}
                old_preview = api.app.state.jobs.create('preview', old_payload)
                claim = api.app.state.jobs.claim(kind='preview')
                self.assertEqual(claim['id'], old_preview)
                name = f"{old_preview}-{claim['token']}.mp4"
                (api.app.state.artifact_dir / name).write_bytes(b'preview')
                self.assertTrue(api.app.state.jobs.finish(old_preview, claim['token'],
                                {'artifact': name, 'projectId': project['id'], 'revision': 1}))
                self.assertTrue(api.app.state.jobs.acknowledge_stopped(old_preview, claim['token']))
                self.assertFalse(self.client.get(f'/api/local/jobs/{old_preview}').json()['renderVersionCompatible'])
                exports_url = f"/api/local/projects/{project['id']}/exports"
                export_body = {'intentId': project['intentId'], 'revision': 1,
                               'previewJobId': old_preview, 'confirmed': True}
                stale = self.client.post(exports_url, json=export_body, headers={'Idempotency-Key': 'stale-export'})
                self.assertEqual(stale.status_code, 409)
                self.assertEqual(stale.json()['detail']['code'], 'PREVIEW_VERSION_MISMATCH')
                old_export = api.app.state.jobs.create('export', old_payload)
                self.assertEqual(self.client.post(f'/api/local/jobs/{old_export}/cancel').status_code, 200)
                retry_export = self.client.post(f'/api/local/jobs/{old_export}/retry',
                                                json={'confirmed': True, 'previewJobId': old_preview},
                                                headers={'Idempotency-Key': 'stale-export-retry'})
                self.assertEqual(retry_export.status_code, 409)
                self.assertEqual(retry_export.json()['detail']['code'], 'PREVIEW_VERSION_MISMATCH')
                old_job = api.app.state.jobs.create('preview', old_payload)
                self.assertEqual(self.client.post(f'/api/local/jobs/{old_job}/cancel').status_code, 200)
                retried = self.client.post(f'/api/local/jobs/{old_job}/retry', json={},
                                           headers={'Idempotency-Key': 'legacy-preview-retry'})
                self.assertEqual(retried.status_code, 202)
                new_id = retried.json()['jobId']
                self.assertNotEqual(new_id, old_job)
                self.assertEqual(api.app.state.jobs.retry_source(new_id)['payload']['renderVersion'],
                                 api.RENDER_VERSION)
            finally:
                api.app.state.uploads = api.app.state.revisions = api.app.state.jobs = api.app.state.artifact_dir = None

    def test_old_executor_result_is_not_reused_for_new_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api.app.state.uploads = api.LocalUploads(root / 'uploads')
            api.app.state.revisions = api.LocalRevisions(root / 'revisions.sqlite')
            api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
            api.app.state.artifact_dir = root / 'artifacts'
            api.app.state.artifact_dir.mkdir()
            try:
                data = b'sample'
                upload = api.app.state.uploads.create(len(data), hashlib.sha256(data).hexdigest())
                api.app.state.uploads.append(upload, 0, data)
                api.app.state.uploads.finish(upload)
                project = api.app.state.revisions.create(self.data['sentences'], [], 45000, '阴天', upload_id=upload)
                api.app.state.revisions.save(project['id'], project['intentId'], 0, 's1', 's1', [], 'contain')
                previews_url = f"/api/local/projects/{project['id']}/previews"
                body = {'intentId': project['intentId'], 'revision': 1}
                first = self.client.post(previews_url, json=body, headers={'Idempotency-Key': 'v2-one'})
                self.assertEqual(first.status_code, 202)
                job_id = first.json()['jobId']
                claim = api.app.state.jobs.claim(kind='preview')
                name = f"{job_id}-{claim['token']}.mp4"
                (api.app.state.artifact_dir / name).write_bytes(b'preview')
                self.assertTrue(api.app.state.jobs.finish(job_id, claim['token'],
                                {'artifact': name, 'projectId': project['id'], 'revision': 1}))
                self.assertTrue(api.app.state.jobs.acknowledge_stopped(job_id, claim['token']))
                self.assertFalse(self.client.get(f'/api/local/jobs/{job_id}').json()['renderVersionCompatible'])
                second = self.client.post(previews_url, json=body, headers={'Idempotency-Key': 'v2-two'})
                self.assertEqual(second.status_code, 202)
                replacement = second.json()['jobId']
                self.assertNotEqual(replacement, job_id)
                stale = api.app.state.jobs.get(job_id)
                self.assertEqual(stale['state'], 'SUCCEEDED')
                self.assertEqual(stale['result']['artifact'], name)
                self.assertEqual(self.client.get(f'/api/local/jobs/{job_id}/media').content, b'preview')
                claim = api.app.state.jobs.claim(kind='preview')
                self.assertEqual(claim['id'], replacement)
                preview_name = f"{replacement}-{claim['token']}.mp4"
                (api.app.state.artifact_dir / preview_name).write_bytes(b'preview')
                self.assertTrue(api.app.state.jobs.finish(replacement, claim['token'],
                                {'artifact': preview_name, 'projectId': project['id'], 'revision': 1,
                                 'renderVersion': api.RENDER_VERSION}))
                self.assertTrue(api.app.state.jobs.acknowledge_stopped(replacement, claim['token']))
                self.assertTrue(self.client.get(f'/api/local/jobs/{replacement}').json()['renderVersionCompatible'])
                exports_url = f"/api/local/projects/{project['id']}/exports"
                export_body = {'intentId': project['intentId'], 'revision': 1,
                               'previewJobId': replacement, 'confirmed': True}
                first_export = self.client.post(exports_url, json=export_body,
                                                headers={'Idempotency-Key': 'export-one'})
                self.assertEqual(first_export.status_code, 202)
                export_id = first_export.json()['jobId']
                claim = api.app.state.jobs.claim(kind='export')
                export_name = f"{export_id}-{claim['token']}.mp4"
                (api.app.state.artifact_dir / export_name).write_bytes(b'export')
                self.assertTrue(api.app.state.jobs.finish(export_id, claim['token'],
                                {'artifact': export_name, 'projectId': project['id'], 'revision': 1}))
                self.assertTrue(api.app.state.jobs.acknowledge_stopped(export_id, claim['token']))
                self.assertFalse(self.client.get(f'/api/local/jobs/{export_id}').json()['renderVersionCompatible'])
                second_export = self.client.post(exports_url, json=export_body,
                                                 headers={'Idempotency-Key': 'export-two'})
                self.assertEqual(second_export.status_code, 202)
                self.assertNotEqual(second_export.json()['jobId'], export_id)
                self.assertEqual(api.app.state.jobs.get(export_id)['state'], 'SUCCEEDED')
                self.assertEqual(self.client.get(f'/api/local/jobs/{export_id}/media').content, b'export')
            finally:
                api.app.state.uploads = api.app.state.revisions = api.app.state.jobs = api.app.state.artifact_dir = None

    def test_project_recovery_returns_only_latest_current_revision_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api.app.state.revisions = api.LocalRevisions(root / 'revisions.sqlite')
            api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
            try:
                project = api.app.state.revisions.create(self.data['sentences'], self.data['sentences'], 45000, '阴天')
                revisions = api.app.state.revisions
                revisions.save(project['id'], project['intentId'], 0, 's1', 's1', [], 'contain')
                payload = {'projectId': project['id'], 'intentId': project['intentId'], 'revision': 1}
                api.app.state.jobs.create('preview', payload)
                latest = api.app.state.jobs.create('preview', payload)
                export = api.app.state.jobs.create('export', payload)
                api.app.state.jobs.create('preview', {**payload, 'intentId': 'other'})
                api.app.state.jobs.create('export', {**payload, 'projectId': 'other'})
                url = f"/api/local/projects/{project['id']}/jobs"
                result = self.client.get(url).json()
                self.assertEqual(result, {'revision': 1, 'intentId': project['intentId'],
                                          'jobs': {'preview': latest, 'export': export}})
                revisions.save(project['id'], project['intentId'], 1, 's1', 's1', [], 'cover')
                self.assertEqual(self.client.get(url).json()['jobs'], {})
                self.assertEqual(self.client.get('/api/local/projects/missing/jobs').status_code, 404)
            finally:
                api.app.state.revisions = api.app.state.jobs = None

    def test_local_project_list_pagination_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            api.app.state.revisions = api.LocalRevisions(Path(tmp) / 'revisions.sqlite')
            try:
                for topic in ('一', '二', '三'):
                    api.app.state.revisions.create(self.data['sentences'], [], 45000, '', topic=topic)
                page = self.client.get('/api/local/projects?limit=2&offset=0')
                self.assertEqual(page.status_code, 200)
                self.assertEqual([p['topic'] for p in page.json()['projects']], ['三', '二'])
                self.assertTrue(page.json()['hasMore'])
                self.assertEqual(len(self.client.get('/api/local/projects?limit=2&offset=2').json()['projects']), 1)
                self.assertEqual(self.client.get('/api/local/projects?limit=101').status_code, 422)
                self.assertEqual(self.client.get('/api/local/projects?offset=-1').status_code, 422)
            finally:
                api.app.state.revisions = None

    def test_delete_requires_confirmation_and_reports_incomplete_cleanup(self):
        from workers.media.local_worker import cleanup_once
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api.app.state.revisions = api.LocalRevisions(root / 'projects.sqlite')
            api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
            api.app.state.uploads = api.LocalUploads(root / 'uploads')
            api.app.state.artifact_dir = None
            try:
                project = api.app.state.revisions.create(self.data['sentences'], [], 45000, '', topic='隐私主题')
                url = f"/api/local/projects/{project['id']}"
                self.assertEqual(self.client.delete(url).status_code, 422)
                self.assertEqual(self.client.delete(url, headers={'X-Cutflow-Confirm': 'delete'}).status_code, 503)
                self.assertEqual(self.client.get(url).status_code, 200)
                api.app.state.artifact_dir = root / 'artifacts'
                api.app.state.artifact_dir.mkdir()
                accepted = self.client.delete(url, headers={'X-Cutflow-Confirm': 'delete'})
                self.assertEqual(accepted.status_code, 202)
                self.assertEqual(accepted.json()['state'], 'DELETING')
                self.assertEqual(self.client.delete(url, headers={'X-Cutflow-Confirm': 'delete'}).status_code, 202)
                self.assertEqual(self.client.get(url).status_code, 404)
                receipt = self.client.get('/api/local/deletions').json()['deletions'][0]
                self.assertEqual(receipt['state'], 'CLEANING')
                self.assertNotIn('隐私主题', str(receipt))
                cleanup_once(api.app.state.uploads, api.app.state.jobs, api.app.state.artifact_dir, api.app.state.revisions)
                receipt = self.client.get('/api/local/deletions').json()['deletions'][0]
                self.assertEqual(receipt['state'], 'RESIDUAL_REVIEW')
                self.assertEqual(self.client.delete('/api/local/projects/missing', headers={'X-Cutflow-Confirm': 'delete'}).status_code, 404)
            finally:
                api.app.state.revisions = api.app.state.jobs = api.app.state.uploads = api.app.state.artifact_dir = None

    def test_expiry_fences_requests_even_without_a_running_worker(self):
        from workers.media.local_worker import cleanup_once
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api.app.state.revisions = api.LocalRevisions(root / 'projects.sqlite')
            api.app.state.jobs = api.LocalJobs(root / 'jobs.sqlite')
            api.app.state.uploads = api.LocalUploads(root / 'uploads')
            api.app.state.artifact_dir = root / 'artifacts'
            api.app.state.artifact_dir.mkdir()
            try:
                data = b'private media'
                upload = api.app.state.uploads.create(len(data), hashlib.sha256(data).hexdigest())
                api.app.state.uploads.append(upload, 0, data)
                source = api.app.state.uploads.finish(upload)
                p1 = api.app.state.revisions.create(self.data['sentences'], [], 45000, '', upload_id=upload)
                p2 = api.app.state.revisions.create(self.data['sentences'], [], 45000, '', upload_id=upload)
                job = api.app.state.jobs.create('preview', {'projectId': p1['id']})
                analysis = api.app.state.jobs.create('analyze', {'uploadId': upload, 'topic': '主题'})
                with api.app.state.revisions.connect() as db:
                    db.execute('UPDATE projects SET expires_at=unixepoch()-1 WHERE id=?', (p1['id'],))
                self.assertEqual(self.client.get(f"/api/local/projects/{p1['id']}").status_code, 404)
                self.assertEqual(self.client.get(f'/api/local/jobs/{job}').status_code, 404)
                self.assertEqual(self.client.get(f"/api/local/projects/{p2['id']}").status_code, 200)
                self.assertEqual(self.client.get(f'/api/local/uploads/{upload}/media').status_code, 200)
                self.assertEqual(self.client.get(f'/api/local/jobs/{analysis}').status_code, 200)
                with api.app.state.revisions.connect() as db:
                    db.execute('UPDATE projects SET expires_at=unixepoch()-1 WHERE id=?', (p2['id'],))
                self.assertEqual(self.client.get(f'/api/local/uploads/{upload}/media').status_code, 404)
                self.assertEqual(self.client.get(f'/api/local/jobs/{analysis}').status_code, 404)
                self.assertTrue(source.exists())  # Access is blocked before a worker cleans the bytes.
                cleanup_once(api.app.state.uploads, api.app.state.jobs, api.app.state.artifact_dir, api.app.state.revisions)
                self.assertFalse(source.exists())
                receipts = self.client.get('/api/local/deletions').json()['deletions']
                self.assertEqual({item['state'] for item in receipts}, {'RESIDUAL_REVIEW'})
            finally:
                api.app.state.revisions = api.app.state.jobs = api.app.state.uploads = api.app.state.artifact_dir = None

    def test_lifecycle_failure_blocks_local_api_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            api.app.state.revisions = api.LocalRevisions(Path(tmp) / 'projects.sqlite')
            try:
                with patch.object(api.app.state.revisions, 'expire_due', side_effect=OSError('unavailable')):
                    self.assertEqual(self.client.get('/api/local/projects').status_code, 503)
                    self.assertEqual(self.client.get('/health').status_code, 200)
            finally:
                api.app.state.revisions = None

    def test_restore_history_creates_new_revision_and_rejects_stale_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            api.app.state.revisions = api.LocalRevisions(Path(tmp) / 'revisions.sqlite')
            try:
                p = api.app.state.revisions.create(self.data['sentences'], self.data['sentences'], 45000, '阴天')
                api.app.state.revisions.save(p['id'], p['intentId'], 0, 's1', 's1', [], 'contain')
                api.app.state.revisions.save(p['id'], p['intentId'], 1, 's1', 's1', [], 'cover')
                base = f"/api/local/projects/{p['id']}/revisions"
                history = self.client.get(base + '?limit=1').json()
                self.assertEqual(history['revisions'][0]['revision'], 2)
                self.assertTrue(history['hasMore'])
                body = {'intentId': p['intentId'], 'baseRevision': 2, 'targetRevision': 1}
                response = self.client.post(base + '/restore', json=body, headers={'Idempotency-Key': 'r1'})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['revision'], 3)
                self.assertEqual(response.json()['edit']['layout'], 'contain')
                self.assertEqual(self.client.post(base + '/restore', json=body, headers={'Idempotency-Key': 'r1'}).json(), response.json())
                stale = self.client.post(base + '/restore', json=body, headers={'Idempotency-Key': 'r2'})
                self.assertEqual(stale.status_code, 409)
                self.assertEqual(stale.json()['detail']['code'], 'REVISION_CONFLICT')
                self.assertEqual(self.client.get('/api/local/projects/missing/revisions').status_code, 404)
            finally:
                api.app.state.revisions = None

    def test_intent_change_fences_old_save_preview_and_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            api.app.state.revisions = api.LocalRevisions(Path(tmp) / 'revisions.sqlite')
            try:
                p = api.app.state.revisions.create(self.data['sentences'], self.data['sentences'], 45000, '阴天')
                api.app.state.revisions.save(p['id'], p['intentId'], 0, 's1', 's1', [], 'contain')
                base = f"/api/local/projects/{p['id']}"
                body = {'baseIntentId': p['intentId'], 'topic': '新主题', 'targetSec': 30, 'requiredKeyword': '晴天'}
                headers = {'Idempotency-Key': 'change-intent'}
                changed = self.client.post(base + '/intent', json=body, headers=headers)
                self.assertEqual(changed.status_code, 200)
                self.assertEqual(self.client.post(base + '/intent', json=body, headers=headers).json(), changed.json())
                project = self.client.get(base).json()
                self.assertFalse(project['hasCurrentRevision'])
                self.assertIsNone(project['latestRevision'])
                old_version = {'intentId': p['intentId'], 'revision': 1}
                self.assertEqual(self.client.post(base + '/previews', json=old_version, headers={'Idempotency-Key': 'preview'}).status_code, 409)
                export = {**old_version, 'previewJobId': 'old', 'confirmed': True}
                self.assertEqual(self.client.post(base + '/exports', json=export, headers={'Idempotency-Key': 'export'}).status_code, 409)
                save = {'intentId': p['intentId'], 'baseRevision': 1, 'firstSentenceId': 's1',
                        'lastSentenceId': 's1', 'layout': 'contain', 'captionOverrides': []}
                self.assertEqual(self.client.post(base + '/revisions', json=save, headers={'Idempotency-Key': 'save'}).status_code, 409)
                save['intentId'] = changed.json()['intentId']
                self.assertEqual(self.client.post(base + '/revisions', json=save, headers={'Idempotency-Key': 'new-save'}).status_code, 422)
            finally:
                api.app.state.revisions = None


if __name__ == '__main__':
    unittest.main()
