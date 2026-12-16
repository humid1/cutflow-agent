"""Single-host development worker. Never expose its queue to untrusted callers."""
from __future__ import annotations

import argparse
import logging
import subprocess
import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'apps' / 'api'))
from local_jobs import LocalJobs
from local_uploads import LocalUploads
if __package__:
    from .analyze import analyze, AnalysisError
    from .revision_render import render_verified
    from .artifact_cleanup import cleanup_artifacts
else:
    from analyze import analyze, AnalysisError
    from revision_render import render_verified
    from artifact_cleanup import cleanup_artifacts


def run_one(jobs: LocalJobs, lease_seconds: int = 60, heartbeat_seconds: float = 2,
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
    def set_stage(stage):
        check_cancel()
        if not jobs.set_stage(job['id'], job['token'], stage):
            lost.set()
            raise RuntimeError('Task cancelled or lease lost')
    try:
        payload = job['payload']
        if job['kind'] in ('preview', 'export'):
            assert artifact_dir is not None
            artifact_dir.mkdir(parents=True, exist_ok=True)
            output = artifact_dir / f"{job['id']}-{job['token']}.mp4"
            try:
                render_verified(Path(payload['source']), output, payload['document'], job['kind'] if job['kind'] == 'export' else 'preview',
                                on_stage=set_stage, attempt_id=f"{job['id']}-{job['token']}", check_cancel=check_cancel)
                check_cancel()
                result = {'artifact': output.name, 'projectId': payload['projectId'], 'revision': payload['revision']}
                if not jobs.finish(job['id'], job['token'], result):
                    output.unlink(missing_ok=True)
            except Exception:
                output.unlink(missing_ok=True)
                raise
        else:
            if artifact_dir is not None:
                artifact_dir.mkdir(parents=True, exist_ok=True)
            result = analyze(Path(payload['source']), Path(payload['model']), payload['topic'],
                             payload.get('targetSec', 45), payload.get('requiredKeyword', ''), payload.get('device', 'cpu'),
                             check_cancel=check_cancel, on_stage=set_stage,
                             work_root=artifact_dir, attempt_id=f"{job['id']}-{job['token']}" if artifact_dir else None)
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


def cleanup_once(uploads: LocalUploads | None, jobs: LocalJobs | None, artifact_dir: Path | None) -> None:
    if uploads is not None:
        try:
            uploads.cleanup_expired()
        except Exception:
            logging.exception('Expired upload cleanup failed; will retry')
    if jobs is not None and artifact_dir is not None:
        try:
            cleanup_artifacts(jobs, artifact_dir)
        except Exception:
            logging.exception('Media artifact cleanup failed; will retry')


def cleanup_loop(uploads: LocalUploads | None, stop: threading.Event, interval: float = 900,
                 jobs: LocalJobs | None = None, artifact_dir: Path | None = None) -> None:
    """Clean expired uploads and stale artifacts independently of long-running jobs."""
    if interval <= 0:
        raise ValueError('Cleanup interval must be positive')
    while not stop.is_set():
        cleanup_once(uploads, jobs, artifact_dir)
        if stop.wait(interval):
            break


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--watch', action='store_true', help='Keep polling until interrupted')
    parser.add_argument('--poll-seconds', type=float, default=2)
    parser.add_argument('--artifacts', type=Path, help='Private directory for completed previews')
    parser.add_argument('--uploads', type=Path, help='Upload directory; clean expired incomplete sessions')
    parser.add_argument('--cleanup-seconds', type=float, default=900, help='Cleanup interval in watch mode')
    args = parser.parse_args()
    jobs = LocalJobs(args.database)
    if args.cleanup_seconds <= 0:
        parser.error('Cleanup interval must be positive')
    uploads = LocalUploads(args.uploads) if args.uploads else None
    if not args.watch:
        cleanup_once(uploads, jobs, args.artifacts)
        run_one(jobs, artifact_dir=args.artifacts)
        return
    if args.poll_seconds <= 0:
        parser.error('Polling interval must be positive')
    stop = threading.Event()
    def request_stop(signum, frame):
        stop.set()
    previous_int = signal.signal(signal.SIGINT, request_stop)
    previous_term = signal.signal(signal.SIGTERM, request_stop)
    cleaner = threading.Thread(target=cleanup_loop, args=(uploads, stop, args.cleanup_seconds, jobs, args.artifacts), daemon=True) if uploads or args.artifacts else None
    try:
        if cleaner:
            cleaner.start()
        run_loop(jobs, stop, args.poll_seconds, args.artifacts)
    finally:
        stop.set()
        if cleaner:
            cleaner.join()
        signal.signal(signal.SIGINT, previous_int)
        signal.signal(signal.SIGTERM, previous_term)


if __name__ == '__main__':
    main()
