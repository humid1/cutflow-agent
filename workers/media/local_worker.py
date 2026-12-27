"""Single-host development worker. Never expose its queue to untrusted callers."""
from __future__ import annotations

import argparse
import logging
import os
import subprocess
import signal
import sqlite3
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'apps' / 'api'))
from local_jobs import LocalJobs
from local_uploads import LocalUploads
from local_revisions import LocalRevisions
from instance_identity import InstanceError, components as instance_components, verify_expected
if __package__:
    from .analyze import analyze, AnalysisError
    from .transcribe import NoSpeechDetected
    from .revision_render import render_verified
    from .artifact_cleanup import cleanup_artifacts
    from .project_cleanup import cleanup_project_jobs, scrub_pending_project
    from .render_profile import RENDER_VERSION
    from .cancellable_process import ChildStillRunning
else:
    from analyze import analyze, AnalysisError
    from transcribe import NoSpeechDetected
    from revision_render import render_verified
    from artifact_cleanup import cleanup_artifacts
    from project_cleanup import cleanup_project_jobs, scrub_pending_project
    from render_profile import RENDER_VERSION
    from cancellable_process import ChildStillRunning


class RenderVersionMismatch(Exception):
    """The queued task targets a render profile this worker does not implement."""


from local_reranker import configured as configured_reranker


def acknowledge_with_retry(jobs: LocalJobs, job_id: str, token: str) -> bool:
    """Retry transient SQLite failures without claiming that an unknown child stopped."""
    for attempt in range(3):
        try:
            return jobs.acknowledge_stopped(job_id, token)
        except sqlite3.OperationalError:
            if attempt == 2:
                raise
            time.sleep(0.1 * (attempt + 1))
    raise AssertionError('unreachable')


def run_one(jobs: LocalJobs, lease_seconds: int = 60, heartbeat_seconds: float = 2,
            artifact_dir: Path | None = None, instance_guard=None) -> bool:
    if heartbeat_seconds <= 0 or heartbeat_seconds >= lease_seconds:
        raise ValueError('Heartbeat must be positive and shorter than the lease')
    if instance_guard:
        instance_guard()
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
                if instance_guard:
                    instance_guard()
                if not jobs.renew(job['id'], job['token'], lease_seconds):
                    lost.set()
                    break
            except Exception:
                lost.set()
                break
    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    def check_cancel():
        if instance_guard:
            instance_guard()
        if lost.is_set():
            raise RuntimeError('Task cancelled or lease lost')
    def set_stage(stage):
        check_cancel()
        if not jobs.set_stage(job['id'], job['token'], stage):
            lost.set()
            raise RuntimeError('Task cancelled or lease lost')
    can_acknowledge = True
    try:
        payload = job['payload']
        if job['kind'] in ('preview', 'export'):
            assert artifact_dir is not None
            if payload.get('renderVersion') != RENDER_VERSION:
                raise RenderVersionMismatch('queued task render version does not match this worker')
            artifact_dir.mkdir(parents=True, exist_ok=True)
            output = artifact_dir / f"{job['id']}-{job['token']}.mp4"
            try:
                render_verified(Path(payload['source']), output, payload['document'], job['kind'] if job['kind'] == 'export' else 'preview',
                                on_stage=set_stage, attempt_id=f"{job['id']}-{job['token']}", check_cancel=check_cancel)
                check_cancel()
                result = {'artifact': output.name, 'projectId': payload['projectId'],
                          'revision': payload['revision'], 'renderVersion': RENDER_VERSION}
                if not jobs.finish(job['id'], job['token'], result):
                    output.unlink(missing_ok=True)
            except Exception:
                output.unlink(missing_ok=True)
                raise
        else:
            if artifact_dir is not None:
                artifact_dir.mkdir(parents=True, exist_ok=True)
            ranker = configured_reranker(check_cancel) if payload.get('useLocalModel') is True else None
            reorder = (ranker.rank if ranker is not None else lambda _: None) if payload.get('useLocalModel') is True else None
            result = analyze(Path(payload['source']), Path(payload['model']), payload['topic'],
                             payload.get('targetSec', 45), payload.get('requiredKeyword', ''), payload.get('device', 'cpu'),
                             check_cancel=check_cancel, on_stage=set_stage,
                             work_root=artifact_dir, attempt_id=f"{job['id']}-{job['token']}" if artifact_dir else None, reorder=reorder)
            check_cancel()
            jobs.finish(job['id'], job['token'], result)
    except Exception as exc:
        stage = exc.stage if isinstance(exc, AnalysisError) else ('render' if isinstance(exc, RenderVersionMismatch) else 'worker')
        cause = exc.cause if isinstance(exc, AnalysisError) else exc
        pending, visited = [exc, cause], set()
        while pending:
            current = pending.pop()
            if current is None or id(current) in visited:
                continue
            visited.add(id(current))
            if isinstance(current, ChildStillRunning):
                can_acknowledge = False
            pending.extend((current.__cause__, current.__context__))
        code = ('NO_SPEECH' if stage == 'transcribe' and isinstance(cause, NoSpeechDetected)
                else 'RENDER_VERSION_MISMATCH' if isinstance(cause, RenderVersionMismatch) else None)
        try:
            if instance_guard:
                instance_guard()
            jobs.fail(job['id'], job['token'], stage, retryable=isinstance(cause, (TimeoutError, subprocess.TimeoutExpired)), code=code)
        except (InstanceError, OSError):
            can_acknowledge = False
    finally:
        stop.set()
        thread.join()
        if can_acknowledge:
            try:
                if instance_guard:
                    instance_guard()
                acknowledge_with_retry(jobs, job['id'], job['token'])
            except Exception:
                logging.exception('Could not record task shutdown; cleanup will wait')
    return True


def run_loop(jobs: LocalJobs, stop: threading.Event, poll_seconds: float = 2, artifact_dir: Path | None = None,
             instance_guard=None) -> None:
    if poll_seconds <= 0:
        raise ValueError('Polling interval must be positive')
    while not stop.is_set():
        try:
            if not run_one(jobs, artifact_dir=artifact_dir, instance_guard=instance_guard):
                stop.wait(poll_seconds)
        except (InstanceError, OSError):
            logging.error('Instance storage check failed; worker stopped')
            stop.set()


def cleanup_once(uploads: LocalUploads | None, jobs: LocalJobs | None, artifact_dir: Path | None,
                 revisions: LocalRevisions | None = None, instance_guard=None) -> None:
    if instance_guard:
        instance_guard()
    if revisions is not None:
        try:
            revisions.expire_due()
        except Exception:
            logging.exception('Project expiry scan failed; will retry')
        prune = getattr(revisions, 'prune_deleted_request_keys', None)
        if prune is not None:
            try:
                prune()
            except Exception:
                logging.exception('Project request tombstone cleanup failed; will retry')
        prune_associations = getattr(revisions, 'prune_cleanup_associations', None)
        if prune_associations is not None:
            try:
                prune_associations()
            except Exception:
                logging.exception('Project cleanup association expiry failed; will retry')
    if uploads is not None:
        if instance_guard:
            instance_guard()
        try:
            uploads.cleanup_expired()
        except Exception:
            logging.exception('Expired upload cleanup failed; will retry')
        prune = getattr(uploads, 'prune_retired_request_keys', None)
        if prune is not None:
            try:
                prune()
            except Exception:
                logging.exception('Upload request tombstone cleanup failed; will retry')
    if jobs is not None and artifact_dir is not None:
        if instance_guard:
            instance_guard()
        try:
            cleanup_artifacts(jobs, artifact_dir)
        except Exception:
            logging.exception('Media artifact cleanup failed; will retry')
    if revisions is not None:
        try:
            after_id = ''
            while True:
                batch = revisions.pending_deletions_batch(limit=100, after_id=after_id)
                for project in batch:
                    if instance_guard:
                        instance_guard()
                    observation = []
                    try:
                        if jobs is None or artifact_dir is None:
                            observation.append('CONFIGURATION_REQUIRED')
                        elif uploads is not None:
                            scrub_pending_project(revisions, jobs, uploads, project, artifact_dir, observation)
                        elif cleanup_project_jobs(revisions, jobs, project['id'], artifact_dir, observation):
                            observation.append('CONFIGURATION_REQUIRED')
                    except Exception:
                        # Exceptions can contain private paths or job payloads; expose only a fixed category.
                        logging.error('Project job cleanup failed; will retry')
                        observation[:] = ['CLEANUP_ERROR']
                    if observation:
                        try:
                            record = getattr(revisions, 'record_cleanup_observation', None)
                            if record is not None:
                                record(project['id'], observation[0])
                        except Exception:
                            logging.error('Could not record cleanup observation; will retry')
                if len(batch) < 100:
                    break
                after_id = batch[-1]['id']
        except (InstanceError, OSError):
            raise
        except Exception:
            logging.exception('Could not list pending deletions; will retry')


def cleanup_loop(uploads: LocalUploads | None, stop: threading.Event, interval: float = 900,
                 jobs: LocalJobs | None = None, artifact_dir: Path | None = None,
                 revisions: LocalRevisions | None = None, instance_guard=None) -> None:
    """Clean expired uploads and stale artifacts independently of long-running jobs."""
    if interval <= 0:
        raise ValueError('Cleanup interval must be positive')
    while not stop.is_set():
        try:
            if instance_guard:
                instance_guard()
            cleanup_once(uploads, jobs, artifact_dir, revisions, instance_guard)
        except (InstanceError, OSError):
            logging.error('Instance storage check failed; cleanup stopped')
            stop.set()
            break
        if stop.wait(interval):
            break


def _existing_store(database: Path, table: str, required_columns: set[str]) -> bool:
    """Check existing stores without creating or migrating files during preflight."""
    if not database.is_file():
        return False
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
            columns = {row[1] for row in db.execute(f'PRAGMA table_info({table})')}
            return required_columns <= columns
    except (sqlite3.Error, OSError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--watch', action='store_true', help='Keep polling until interrupted')
    parser.add_argument('--poll-seconds', type=float, default=2)
    parser.add_argument('--artifacts', type=Path, help='Private directory for completed previews')
    parser.add_argument('--uploads', type=Path, help='Upload directory; clean expired incomplete sessions')
    parser.add_argument('--projects', type=Path, help='Project database; clean quiescent pending-deletion jobs')
    parser.add_argument('--instance-id', default=os.getenv('CUTFLOW_INSTANCE_ID'), help='Expected local instance ID')
    parser.add_argument('--recovery-id', default=os.getenv('CUTFLOW_RECOVERY_ID'), help='Expected restored backup ID')
    parser.add_argument('--cleanup-seconds', type=float, default=900, help='Cleanup interval in watch mode')
    args = parser.parse_args()
    if args.projects and not args.artifacts:
        parser.error('--projects requires the configured --artifacts directory')
    if args.projects and not args.projects.is_file():
        parser.error('Project database must already exist')
    if args.projects:
        if not _existing_store(args.projects, 'projects', {'id', 'transcript', 'cues'}):
            parser.error('Project database is invalid or unavailable')
        if not _existing_store(args.database, 'jobs', {'id', 'kind', 'payload', 'state'}):
            parser.error('Job database must already exist and be valid')
        if not args.artifacts.is_dir():
            parser.error('Artifact directory must already exist')
        if args.uploads and (not args.uploads.is_dir() or not _existing_store(
                args.uploads / 'uploads.sqlite', 'uploads', {'id', 'size', 'digest', 'state'})):
            parser.error('Upload directory and database must already exist and be valid')
    items = instance_components(args.projects, args.database, args.uploads, args.artifacts)
    try:
        verify_expected(items, args.instance_id, args.recovery_id)
    except (InstanceError, OSError) as exc:
        parser.error(f'Instance storage check failed: {exc}')
    instance_guard = lambda: verify_expected(items, args.instance_id, args.recovery_id)
    if args.artifacts:
        args.artifacts.mkdir(parents=True, exist_ok=True)
    jobs = LocalJobs(args.database)
    if args.cleanup_seconds <= 0:
        parser.error('Cleanup interval must be positive')
    uploads = LocalUploads(args.uploads) if args.uploads else None
    revisions = LocalRevisions(args.projects) if args.projects else None
    if not args.watch:
        instance_guard()
        cleanup_once(uploads, jobs, args.artifacts, revisions, instance_guard)
        run_one(jobs, artifact_dir=args.artifacts, instance_guard=instance_guard)
        return
    if args.poll_seconds <= 0:
        parser.error('Polling interval must be positive')
    stop = threading.Event()
    def request_stop(signum, frame):
        stop.set()
    previous_int = signal.signal(signal.SIGINT, request_stop)
    previous_term = signal.signal(signal.SIGTERM, request_stop)
    cleaner = threading.Thread(target=cleanup_loop, args=(uploads, stop, args.cleanup_seconds, jobs, args.artifacts, revisions, instance_guard), daemon=True) if uploads or args.artifacts else None
    try:
        if cleaner:
            cleaner.start()
        run_loop(jobs, stop, args.poll_seconds, args.artifacts, instance_guard)
    finally:
        stop.set()
        if cleaner:
            cleaner.join()
        signal.signal(signal.SIGINT, previous_int)
        signal.signal(signal.SIGTERM, previous_term)


if __name__ == '__main__':
    main()
