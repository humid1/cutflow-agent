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
    if not revisions.project_deleting(project_id):
        return False
    root = artifact_dir.resolve()
    if not root.is_dir():
        return False
    rows, quiescent = jobs.prepare_project_cleanup(project_id)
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
    if not jobs.mark_project_outputs_for_cleanup(project_id, ids):
        return False
    cleanup_artifacts(jobs, root, only_job_ids=set(ids))
    for path in root.iterdir():
        if any(path.name.startswith(prefix) for job_id in ids
               for prefix in (job_id + '-', '.cutflow-render-' + job_id + '-', '.cf-a-' + job_id + '-')):
            return False
    return jobs.purge_project_jobs(project_id, ids)
