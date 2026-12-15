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
from revision_render import render_verified


def run_one(jobs: LocalJobs, lease_seconds: int = 60, heartbeat_seconds: float = 15,
            artifact_dir: Path | None = None) -> bool:
    if heartbeat_seconds <= 0 or heartbeat_seconds >= lease_seconds:
        raise ValueError('Heartbeat must be positive and shorter than the lease')
    job = jobs.claim(lease_seconds, kind='analyze')
    if job is None and artifact_dir is not None:
        job = jobs.claim(lease_seconds, kind='preview')
    if job is None and artifact_dir is not None:
        job = jobs.claim(lease_seconds, kind='export')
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
        if job['kind'] in ('preview', 'export'):
            assert artifact_dir is not None
            artifact_dir.mkdir(parents=True, exist_ok=True)
            output = artifact_dir / f"{job['id']}-{job['token']}.mp4"
            try:
                render_verified(Path(payload['source']), output, payload['document'], job['kind'] if job['kind'] == 'export' else 'preview')
                check_cancel()
                result = {'artifact': output.name, 'projectId': payload['projectId'], 'revision': payload['revision']}
                if not jobs.finish(job['id'], job['token'], result):
                    output.unlink(missing_ok=True)
            except Exception:
                output.unlink(missing_ok=True)
                raise
        else:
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


def run_loop(jobs: LocalJobs, stop: threading.Event, poll_seconds: float = 2, artifact_dir: Path | None = None) -> None:
    if poll_seconds <= 0:
        raise ValueError('Polling interval must be positive')
    while not stop.is_set():
        if not run_one(jobs, artifact_dir=artifact_dir):
            stop.wait(poll_seconds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--watch', action='store_true', help='Keep polling until interrupted')
    parser.add_argument('--poll-seconds', type=float, default=2)
    parser.add_argument('--artifacts', type=Path, help='Private directory for completed previews')
    args = parser.parse_args()
    jobs = LocalJobs(args.database)
    if not args.watch:
        run_one(jobs, artifact_dir=args.artifacts)
        return
    if args.poll_seconds <= 0:
        parser.error('Polling interval must be positive')
    stop = threading.Event()
    def request_stop(signum, frame):
        stop.set()
    previous_int = signal.signal(signal.SIGINT, request_stop)
    previous_term = signal.signal(signal.SIGTERM, request_stop)
    try:
        run_loop(jobs, stop, args.poll_seconds, args.artifacts)
    finally:
        signal.signal(signal.SIGINT, previous_int)
        signal.signal(signal.SIGTERM, previous_term)


if __name__ == '__main__':
    main()
