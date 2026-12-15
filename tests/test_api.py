import importlib.util
import unittest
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

    def test_returns_source_grounded_candidates(self):
        response = self.client.post('/api/local/plan', json=self.data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['candidates'][0]['evidenceSentenceIds'], ['s1'])

    def test_missing_keyword_and_invalid_time(self):
        self.data['requiredKeyword'] = '晴天'
        self.assertEqual(self.client.post('/api/local/plan', json=self.data).json(), {'candidates': []})
        self.data['sentences'][0]['endMs'] = 0
        self.assertEqual(self.client.post('/api/local/plan', json=self.data).status_code, 422)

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

    def test_edit_validation_rejects_duplicate_cue_ids(self):
        cue = {'id': 'c1', 'startMs': 0, 'endMs': 1000, 'text': '阴天'}
        request = {'durationMs': 45000, 'firstSentenceId': 's1', 'lastSentenceId': 's1',
                   'sentences': self.data['sentences'], 'cues': [cue, cue]}
        response = self.client.post('/api/local/edit/validate', json=request)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()['detail']['code'], 'INVALID_CUE')


if __name__ == '__main__':
    unittest.main()
