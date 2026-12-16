import os
import socket
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class StartupImportsTest(unittest.TestCase):
    def test_api_and_worker_import_in_fresh_process(self):
        env = {key: value for key, value in os.environ.items()
               if key != 'PYTHONPATH' and not key.startswith('CUTFLOW_')}
        result = subprocess.run([sys.executable, '-c',
                                 'from apps.api.main import app; '
                                 'import workers.media.local_worker; '
                                 'assert app.title'], cwd=ROOT, env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_worker_script_entrypoint(self):
        env = {key: value for key, value in os.environ.items()
               if key != 'PYTHONPATH' and not key.startswith('CUTFLOW_')}
        result = subprocess.run([sys.executable, 'workers/media/local_worker.py', '--help'],
                                cwd=ROOT, env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_documented_uvicorn_entrypoint_serves_health(self):
        env = {key: value for key, value in os.environ.items()
               if key != 'PYTHONPATH' and not key.startswith('CUTFLOW_')}
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
        process = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'apps.api.main:app',
                                    '--host', '127.0.0.1', '--port', str(port), '--log-level', 'error'],
                                   cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    self.fail(f'API exited during startup: {process.returncode}')
                try:
                    with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=0.5) as response:
                        self.assertEqual(response.status, 200)
                        self.assertIn(b'"ok"', response.read())
                        return
                except (urllib.error.URLError, TimeoutError):
                    time.sleep(0.05)
            self.fail('API did not become ready')
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
