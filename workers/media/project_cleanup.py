"""Conservatively clear quiescent project jobs; project and upload deletion is separate."""
from __future__ import annotations

import json
import re
from pathlib import Path

if __package__:
    from .artifact_cleanup import cleanup_artifacts
else:
    from artifact_cleanup import cleanup_artifacts


def cleanup_project_jobs(revisions, jobs, project_id: str, artifact_dir: Path) -> bool:
    deleting, owner = revisions.deleting_project_owner(project_id)
    if not deleting:
        return False
    root = artifact_dir.resolve()
    if not root.is_dir():
        return False
    rows, quiescent = jobs.prepare_project_cleanup(project_id, owner)
    if not quiescent:
        return False
    ids = []
    for row in rows:
        job_id = row['id']
        if not re.fullmatch(r'[0-9a-f]{32}', job_id):
            return False
        try:
            payload = json.loads(row['payload'])
            result = json.loads(row['result']) if row['result'] else None
        except (TypeError, ValueError):
            return False
        if not isinstance(payload, dict) or (result is not None and not isinstance(result, dict)):
            return False
        subjects = [value for value in (payload.get('projectId'), (result or {}).get('projectId')) if value is not None]
        if not subjects or any(value != project_id for value in subjects):
            return False
        artifact = (result or {}).get('artifact')
        if artifact is not None and (not isinstance(artifact, str) or
                                     not re.fullmatch(re.escape(job_id) + r'-[0-9a-f]{32}\.mp4', artifact)):
            return False
        ids.append(job_id)
    if not jobs.mark_project_outputs_for_cleanup(project_id, ids, owner):
        return False
    cleanup_artifacts(jobs, root, only_job_ids=set(ids))
    for path in root.iterdir():
        if any(path.name.startswith(prefix) for job_id in ids
               for prefix in (job_id + '-', '.cutflow-render-' + job_id + '-', '.cf-a-' + job_id + '-')):
            return False
    return jobs.purge_project_jobs(project_id, ids, owner)


def cleanup_retired_upload(revisions, jobs, uploads, upload_id: str, artifact_dir: Path) -> bool:
    if not re.fullmatch(r'[0-9a-f]{32}', upload_id):
        return False
    status = revisions.retired_upload_status(upload_id)
    if status == 'CLEANED':
        return True
    if status != 'PENDING':
        return False
    consistent, owner = revisions.retired_upload_owner(upload_id)
    if not consistent:
        return False
    upload_exists, upload_owner = uploads.retired_owner(upload_id)
    if upload_exists and upload_owner != owner:
        return False
    root = artifact_dir.resolve()
    if not root.is_dir():
        return False
    rows, quiescent = jobs.prepare_upload_cleanup(upload_id, owner)
    if not quiescent:
        return False
    ids = [row['id'] for row in rows]
    if any(not re.fullmatch(r'[0-9a-f]{32}', job_id) for job_id in ids):
        return False
    cleanup_artifacts(jobs, root, only_job_ids=set(ids))
    for path in root.iterdir():
        if any(path.name.startswith(prefix) for job_id in ids
               for prefix in (job_id + '-', '.cutflow-render-' + job_id + '-', '.cf-a-' + job_id + '-')):
            return False
    if not jobs.purge_upload_jobs(upload_id, ids, owner):
        return False
    if not uploads.erase_retired(upload_id, expected_owner=owner):
        return False
    return revisions.mark_retired_upload_cleaned(upload_id)


def scrub_pending_project(revisions, jobs, uploads, project: dict, artifact_dir: Path) -> bool:
    project_id, upload_id = project['id'], project['uploadId']
    if not cleanup_project_jobs(revisions, jobs, project_id, artifact_dir):
        return False
    if upload_id is not None:
        status = revisions.retired_upload_status(upload_id)
        if status == 'CONFLICT':
            return False
        if status == 'PENDING' and not cleanup_retired_upload(revisions, jobs, uploads, upload_id, artifact_dir):
            return False
    return revisions.scrub_project_data(project_id)
