"""Conservatively clear quiescent project jobs; project and upload deletion is separate."""
from __future__ import annotations

import json
import re
from pathlib import Path

if __package__:
    from .artifact_cleanup import cleanup_artifacts
else:
    from artifact_cleanup import cleanup_artifacts


def _blocked(observation: list[str] | None, reason: str) -> bool:
    if observation is not None:
        observation[:] = [reason]
    return False


def cleanup_project_jobs(revisions, jobs, project_id: str, artifact_dir: Path, observation: list[str] | None = None) -> bool:
    deleting, owner = revisions.deleting_project_owner(project_id)
    if not deleting:
        return False
    root = artifact_dir.resolve()
    if not root.is_dir():
        return _blocked(observation, 'ARTIFACT_DIRECTORY_UNAVAILABLE')
    try:
        rows, quiescent = jobs.prepare_project_cleanup(project_id, owner)
    except (ValueError, TypeError):
        if observation is None:
            raise
        return _blocked(observation, 'CONSISTENCY_REVIEW')
    if not quiescent:
        return _blocked(observation, 'UNCONFIRMED_EXECUTION')
    ids = []
    for row in rows:
        job_id = row['id']
        if not re.fullmatch(r'[0-9a-f]{32}', job_id):
            return _blocked(observation, 'CONSISTENCY_REVIEW')
        try:
            payload = json.loads(row['payload'])
            result = json.loads(row['result']) if row['result'] else None
        except (TypeError, ValueError):
            return _blocked(observation, 'CONSISTENCY_REVIEW')
        if not isinstance(payload, dict) or (result is not None and not isinstance(result, dict)):
            return _blocked(observation, 'CONSISTENCY_REVIEW')
        subjects = [value for value in (payload.get('projectId'), (result or {}).get('projectId')) if value is not None]
        if not subjects or any(value != project_id for value in subjects):
            return _blocked(observation, 'CONSISTENCY_REVIEW')
        artifact = (result or {}).get('artifact')
        if artifact is not None and (not isinstance(artifact, str) or
                                     not re.fullmatch(re.escape(job_id) + r'-[0-9a-f]{32}\.mp4', artifact)):
            return _blocked(observation, 'CONSISTENCY_REVIEW')
        ids.append(job_id)
    if not jobs.mark_project_outputs_for_cleanup(project_id, ids, owner):
        return _blocked(observation, 'PROJECT_CLEANUP_PENDING')
    cleanup_artifacts(jobs, root, only_job_ids=set(ids))
    for path in root.iterdir():
        if any(path.name.startswith(prefix) for job_id in ids
               for prefix in (job_id + '-', '.cutflow-render-' + job_id + '-', '.cf-a-' + job_id + '-')):
            return _blocked(observation, 'ARTIFACTS_REMAIN')
    return jobs.purge_project_jobs(project_id, ids, owner) or _blocked(observation, 'PROJECT_CLEANUP_PENDING')


def cleanup_retired_upload(revisions, jobs, uploads, upload_id: str, artifact_dir: Path, observation: list[str] | None = None) -> bool:
    if not re.fullmatch(r'[0-9a-f]{32}', upload_id):
        return _blocked(observation, 'CONSISTENCY_REVIEW')
    status = revisions.retired_upload_status(upload_id)
    if status == 'CLEANED':
        return True
    if status != 'PENDING':
        return _blocked(observation, 'CONSISTENCY_REVIEW')
    consistent, owner = revisions.retired_upload_owner(upload_id)
    if not consistent:
        return _blocked(observation, 'CONSISTENCY_REVIEW')
    upload_exists, upload_owner = uploads.retired_owner(upload_id)
    if upload_exists and upload_owner != owner:
        return _blocked(observation, 'CONSISTENCY_REVIEW')
    root = artifact_dir.resolve()
    if not root.is_dir():
        return _blocked(observation, 'ARTIFACT_DIRECTORY_UNAVAILABLE')
    try:
        rows, quiescent = jobs.prepare_upload_cleanup(upload_id, owner)
    except (ValueError, TypeError):
        if observation is None:
            raise
        return _blocked(observation, 'CONSISTENCY_REVIEW')
    if not quiescent:
        return _blocked(observation, 'UNCONFIRMED_EXECUTION')
    ids = [row['id'] for row in rows]
    if any(not re.fullmatch(r'[0-9a-f]{32}', job_id) for job_id in ids):
        return _blocked(observation, 'CONSISTENCY_REVIEW')
    cleanup_artifacts(jobs, root, only_job_ids=set(ids))
    for path in root.iterdir():
        if any(path.name.startswith(prefix) for job_id in ids
               for prefix in (job_id + '-', '.cutflow-render-' + job_id + '-', '.cf-a-' + job_id + '-')):
            return _blocked(observation, 'ARTIFACTS_REMAIN')
    if not jobs.purge_upload_jobs(upload_id, ids, owner):
        return _blocked(observation, 'UPLOAD_CLEANUP_PENDING')
    if not uploads.erase_retired(upload_id, expected_owner=owner):
        return _blocked(observation, 'UPLOAD_CLEANUP_PENDING')
    return revisions.mark_retired_upload_cleaned(upload_id) or _blocked(observation, 'UPLOAD_CLEANUP_PENDING')


def scrub_pending_project(revisions, jobs, uploads, project: dict, artifact_dir: Path, observation: list[str] | None = None) -> bool:
    project_id, upload_id = project['id'], project['uploadId']
    if not cleanup_project_jobs(revisions, jobs, project_id, artifact_dir, observation):
        return False
    if upload_id is not None:
        status = revisions.retired_upload_status(upload_id)
        if status == 'CONFLICT':
            return _blocked(observation, 'CONSISTENCY_REVIEW')
        if status == 'PENDING' and not cleanup_retired_upload(revisions, jobs, uploads, upload_id, artifact_dir, observation):
            return False
    return revisions.scrub_project_data(project_id) or _blocked(observation, 'PROJECT_CLEANUP_PENDING')
