"""Clean only identifiable, unprotected worker artifacts in the configured private directory."""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path

FINAL = re.compile(r'^([0-9a-f]{32})-([0-9a-f]{32})\.mp4$')
TEMP = re.compile(r'^\.cutflow-render-([0-9a-f]{32})-([0-9a-f]{32})-[a-z0-9_]{8}$')
ANALYSIS = re.compile(r'^\.cf-a-([0-9a-f]{32})-([0-9a-f]{32})-[a-z0-9_]{8}$')


def is_link(path: Path) -> bool:
    return path.is_symlink() or getattr(os.path, 'isjunction', lambda _: False)(path)


def remove_analysis_directory(path: Path) -> bool:
    """Delete only the exact known analysis layout; leave unfamiliar content intact."""
    files = []
    for child in path.iterdir():
        if is_link(child):
            return False
        if child.name in ('speech.wav', 'transcript.json') and child.is_file():
            files.append(child)
        else:
            return False
    for file in files:
        file.unlink()
    path.rmdir()
    return True


def cleanup_artifacts(jobs, artifact_dir: Path, only_job_ids: set[str] | None = None) -> int:
    root = artifact_dir.resolve()
    if not root.is_dir():
        return 0
    removed = 0
    for path in root.iterdir():
        final, temporary, analysis = FINAL.fullmatch(path.name), TEMP.fullmatch(path.name), ANALYSIS.fullmatch(path.name)
        match = final or temporary or analysis
        if not match:
            continue
        if only_job_ids is not None and match[1] not in only_job_ids:
            continue
        try:
            # Never traverse links or junctions, including a link to another child of root.
            if is_link(path):
                continue
            if path.resolve().parent != root:
                continue
            if analysis:
                if not jobs.may_cleanup_analysis(match[1], match[2]):
                    continue
            elif not jobs.may_cleanup_artifact(match[1], match[2], temporary=bool(temporary)):
                continue
            if final and path.is_file():
                path.unlink()
                removed += 1
            elif temporary and path.is_dir():
                children = list(path.iterdir())
                if any(child.name not in ('candidate.mp4', 'captions.ass') or is_link(child) or not child.is_file() for child in children):
                    continue
                for child in children:
                    child.unlink()
                path.rmdir()
                removed += 1
            elif analysis and path.is_dir() and remove_analysis_directory(path):
                removed += 1
        except OSError:
            # Files still held by a cancelled process are retried on the next pass.
            logging.warning('Could not clean a stale media artifact; will retry')
    return removed
