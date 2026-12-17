import asyncio
import tempfile
import unittest
from pathlib import Path

from apps.api.guarded_media import GuardedMediaResponse, MediaStreamInterrupted


class GuardedMediaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'test.mp4'
        self.data = b'0123456789' * 20000
        self.path.write_bytes(self.data)

    def run_response(self, allowed, headers=(), on_message=None):
        async def run():
            scope = {'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'},
                     'method': 'GET', 'headers': list(headers),
                     'extensions': {'http.response.pathsend': {}}}
            messages = []
            async def receive():
                return {'type': 'http.request', 'body': b'', 'more_body': False}
            async def send(message):
                messages.append(message)
                if on_message:
                    on_message(message)
            response = GuardedMediaResponse(self.path, allowed=allowed, media_type='video/mp4')
            try:
                await response(scope, receive, send)
            except MediaStreamInterrupted:
                return messages, True
            return messages, False
        return asyncio.run(run())

    def test_before_headers_denial_returns_404_even_with_sendfile_extension(self):
        messages, interrupted = self.run_response(lambda: False)
        self.assertFalse(interrupted)
        self.assertEqual(messages[0]['status'], 404)
        self.assertEqual(messages[1]['body'], b'')
        self.assertFalse(any(message['type'] == 'http.response.pathsend' for message in messages))

    def test_full_and_multipart_ranges_keep_framework_protocol(self):
        messages, interrupted = self.run_response(lambda: True)
        self.assertFalse(interrupted)
        self.assertEqual(messages[0]['status'], 200)
        self.assertEqual(b''.join(m.get('body', b'') for m in messages[1:]), self.data)
        self.assertFalse(any(message['type'] == 'http.response.pathsend' for message in messages))
        messages, interrupted = self.run_response(lambda: True, [(b'range', b'bytes=1-3,10-12')])
        self.assertFalse(interrupted)
        self.assertEqual(messages[0]['status'], 206)
        body = b''.join(m.get('body', b'') for m in messages[1:])
        self.assertIn(b'Content-Range: bytes 1-3/200000', body)
        self.assertIn(b'Content-Range: bytes 10-12/200000', body)
        self.assertIn(b'123', body)
        self.assertIn(b'012', body)

    def test_access_check_failure_after_first_block_interrupts(self):
        state = {'allowed': True}
        def on_message(message):
            if message['type'] == 'http.response.body' and message.get('body'):
                state['allowed'] = False
        messages, interrupted = self.run_response(lambda: state['allowed'], on_message=on_message)
        self.assertTrue(interrupted)
        self.assertEqual(messages[0]['status'], 200)
        body = b''.join(m.get('body', b'') for m in messages[1:])
        self.assertEqual(body, self.data[:65536])
        self.assertTrue(messages[-1]['more_body'])
