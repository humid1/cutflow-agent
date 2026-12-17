"""Run a child process while observing a worker's cancellation or lost lease."""
from __future__ import annotations

import subprocess
import time


class ChildStillRunning(RuntimeError):
    """A child could not be reaped; callers must not attest that the attempt stopped."""


def run_cancellable(args, *, check_cancel, timeout=None, capture_output=False, text=False, cwd=None,
                    encoding=None, errors=None):
    check_cancel()
    start = time.monotonic()
    process = subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE if capture_output else None,
                               stderr=subprocess.PIPE if capture_output else None, text=text,
                               encoding=encoding, errors=errors)
    try:
        while True:
            check_cancel()
            remaining = None if timeout is None else timeout - (time.monotonic() - start)
            if remaining is not None and remaining <= 0:
                raise subprocess.TimeoutExpired(args, timeout)
            try:
                stdout, stderr = process.communicate(timeout=min(0.25, remaining) if remaining is not None else 0.25)
                break
            except subprocess.TimeoutExpired:
                continue
        check_cancel()
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, args, output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
    except BaseException:
        try:
            if process.poll() is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
            try:
                process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                process.communicate(timeout=2)
        except (OSError, subprocess.SubprocessError) as exc:
            # A reaped parent can still have descendants holding inherited pipes.
            # If shutdown cannot be confirmed, never attest that the attempt stopped.
            raise ChildStillRunning('Could not confirm child process shutdown') from exc
        raise
