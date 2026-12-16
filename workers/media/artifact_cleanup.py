"""Clean only identifiable, unprotected worker artifacts in the configured private directory."""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path

FINAL = re.compile(r'^([0-9a-f]{32})-([0-9a-f]{32})\.mp4$')
TEMP = re.compile(r'^\.cutflow-render-([0-9a-f]{32})-([0-9a-f]{32})-[a-z0-9_]{8}$')


def cleanup_artifacts(jobs, artifact_dir: Path) -> int:
    root = artifact_dir.resolve()
    if not root.is_dir():
        return 0
    removed = 0
    for path in root.iterdir():
        final, temporary = FINAL.fullmatch(path.name), TEMP.fullmatch(path.name)
        match = final or temporary
        if not match:
            continue
        try:
            # Never traverse links or junctions, including a link to another child of root.
            if path.is_symlink() or getattr(os.path, 'isjunction', lambda _: False)(path):
                continue
            if path.resolve().parent != root:
                continue
            if not jobs.may_cleanup_artifact(match[1], match[2], temporary=bool(temporary)):
                continue
            if final and path.is_file():
                path.unlink()
                removed += 1
            elif temporary and path.is_dir():
                children = list(path.iterdir())
                if any(child.name != 'candidate.mp4' or child.is_symlink() or not child.is_file() for child in children):
                    continue
                for child in children:
                    child.unlink()
                path.rmdir()
                removed += 1
        except OSError:
            # Files still held by a cancelled process are retried on the next pass.
            logging.warning('Could not clean a stale media artifact; will retry')
    return removed
