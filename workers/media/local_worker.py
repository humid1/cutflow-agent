"""Single-host development worker. Never expose its queue to untrusted callers."""
from __future__ import annotations

import argparse
import subprocess
import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'apps' / 'api'))
from local_jobs import LocalJobs
from analyze import analyze, AnalysisError


def run_one(jobs: LocalJobs, lease_seconds: int = 60, heartbeat_seconds: float = 15) -> bool:
    if heartbeat_seconds <= 0 or heartbeat_seconds >= lease_seconds:
        raise ValueError('Heartbeat must be positive and shorter than the lease')
    job = jobs.claim(lease_seconds, kind='analyze')
    if job is None:
        return False
    stop = threading.Event()
    lost = threading.Event()
    def heartbeat():
        while not stop.wait(heartbeat_seconds):
            try:
                if not jobs.renew(job['id'], job['token'], lease_seconds):
                    lost.set()
                    break
            except Exception:
                lost.set()
                break
    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    def check_cancel():
        if lost.is_set():
            raise RuntimeError('Task cancelled or lease lost')
    try:
        payload = job['payload']
        result = analyze(Path(payload['source']), Path(payload['model']), payload['topic'],
                         payload.get('targetSec', 45), payload.get('requiredKeyword', ''), payload.get('device', 'cpu'),
                         check_cancel=check_cancel)
        jobs.finish(job['id'], job['token'], result)
    except Exception as exc:
        stage = exc.stage if isinstance(exc, AnalysisError) else 'worker'
        cause = exc.cause if isinstance(exc, AnalysisError) else exc
        jobs.fail(job['id'], job['token'], stage, retryable=isinstance(cause, (TimeoutError, subprocess.TimeoutExpired)))
    finally:
        stop.set()
        thread.join()
    return True


def run_loop(jobs: LocalJobs, stop: threading.Event, poll_seconds: float = 2) -> None:
    if poll_seconds <= 0:
        raise ValueError('Polling interval must be positive')
    while not stop.is_set():
        if not run_one(jobs):
            stop.wait(poll_seconds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--watch', action='store_true', help='Keep polling until interrupted')
    parser.add_argument('--poll-seconds', type=float, default=2)
    args = parser.parse_args()
    jobs = LocalJobs(args.database)
    if not args.watch:
        run_one(jobs)
        return
    if args.poll_seconds <= 0:
        parser.error('Polling interval must be positive')
    stop = threading.Event()
    def request_stop(signum, frame):
        stop.set()
    previous_int = signal.signal(signal.SIGINT, request_stop)
    previous_term = signal.signal(signal.SIGTERM, request_stop)
    try:
        run_loop(jobs, stop, args.poll_seconds)
    finally:
        signal.signal(signal.SIGINT, previous_int)
        signal.signal(signal.SIGTERM, previous_term)


if __name__ == '__main__':
    main()
