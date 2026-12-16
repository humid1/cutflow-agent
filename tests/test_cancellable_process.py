import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'workers/media'))
from cancellable_process import run_cancellable


class CancellableProcessTest(unittest.TestCase):
    def test_cancel_stops_and_reaps_running_child(self):
        with tempfile.TemporaryDirectory() as folder:
            ready = Path(folder) / 'ready'
            cancel = threading.Event()
            failures = []
            def check():
                if cancel.is_set():
                    raise RuntimeError('cancelled')
            def run():
                try:
                    run_cancellable([sys.executable, '-c',
                                     'import pathlib,sys,time; pathlib.Path(sys.argv[1]).touch(); time.sleep(30)',
                                     str(ready)], check_cancel=check)
                except Exception as exc:
                    failures.append(exc)
            original = subprocess.Popen
            children = []
            def start(*args, **kwargs):
                child = original(*args, **kwargs)
                children.append(child)
                return child
            with patch('cancellable_process.subprocess.Popen', side_effect=start):
                thread = threading.Thread(target=run)
                thread.start()
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                try:
                    self.assertTrue(ready.exists())
                finally:
                    cancel.set()
                    thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0], RuntimeError)
            self.assertIsNotNone(children[0].poll())

    def test_timeout_and_output(self):
        result = run_cancellable([sys.executable, '-c', 'print("ok")'], check_cancel=lambda: None,
                                 capture_output=True, text=True, timeout=5)
        self.assertEqual(result.stdout.strip(), 'ok')
        with self.assertRaises(subprocess.TimeoutExpired):
            run_cancellable([sys.executable, '-c', 'import time; time.sleep(30)'],
                            check_cancel=lambda: None, timeout=0.1)
