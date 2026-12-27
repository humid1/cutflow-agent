"""List and explicitly remove legacy temporary artifacts in a private artifact directory."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'apps' / 'api'))
from instance_identity import InstanceError, components as instance_components, verify_expected

if __package__:
    from .artifact_cleanup import ANALYSIS, FINAL, TEMP, is_link
else:
    from artifact_cleanup import ANALYSIS, FINAL, TEMP, is_link

LEGACY_RENDER_PREFIX = '.cutflow-render-'
LEGACY_ANALYSIS_PREFIX = '.cf-a-'
LAYOUTS = {
    'legacy_render': {'candidate.mp4', 'captions.ass'},
    'legacy_analysis': {'speech.wav', 'transcript.json'},
}


def classify(path: Path) -> str:
    if is_link(path):
        return 'link'
    if FINAL.fullmatch(path.name) or TEMP.fullmatch(path.name) or ANALYSIS.fullmatch(path.name):
        return 'managed'
    if path.name.startswith(LEGACY_RENDER_PREFIX):
        return 'legacy_render'
    if path.name.startswith(LEGACY_ANALYSIS_PREFIX):
        return 'legacy_analysis'
    return 'unknown'


def list_entries(root: Path) -> list[dict]:
    root = root.resolve()
    if not root.is_dir():
        return []
    entries = []
    now = time.time()
    for path in sorted(root.iterdir(), key=lambda item: item.name):
        kind = classify(path)
        if kind == 'managed':
            continue
        try:
            stat = path.lstat()
        except OSError:
            continue
        entries.append({
            'name': path.name,
            'kind': kind,
            'directory': path.is_dir() and not is_link(path),
            'ageHours': round(max(0.0, now - stat.st_mtime) / 3600, 2),
        })
    return entries


def remove_entry(root: Path, name: str, min_age_hours: float = 24.0) -> str:
    if not isinstance(name, str) or not name or Path(name).name != name or name in ('.', '..'):
        raise ValueError('INVALID_NAME')
    if not isinstance(min_age_hours, (int, float)) or min_age_hours < 0:
        raise ValueError('INVALID_AGE')
    root = root.resolve()
    path = root / name
    if not path.exists() and not is_link(path):
        raise ValueError('NOT_FOUND')
    if is_link(path):
        raise ValueError('LINK_REFUSED')
    if path.resolve().parent != root:
        raise ValueError('INVALID_NAME')
    kind = classify(path)
    if kind not in LAYOUTS:
        raise ValueError('NOT_LEGACY')
    if not path.is_dir():
        raise ValueError('UNEXPECTED_LAYOUT')
    age_hours = max(0.0, time.time() - path.lstat().st_mtime) / 3600
    if age_hours < min_age_hours:
        raise ValueError('TOO_RECENT')
    allowed = LAYOUTS[kind]
    children = list(path.iterdir())
    if any(is_link(child) or not child.is_file() or child.name not in allowed for child in children):
        raise ValueError('UNEXPECTED_LAYOUT')
    for child in children:
        child.unlink()
    path.rmdir()
    return kind


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('artifact_dir', type=Path)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('list', help='List entries not handled by automatic cleanup')
    remove = commands.add_parser('remove', help='Remove one verified legacy temporary directory')
    remove.add_argument('name')
    remove.add_argument('--min-age-hours', type=float, default=24.0)
    remove.add_argument('--confirm', action='store_true')
    remove.add_argument('--projects-db', type=Path)
    remove.add_argument('--instance-id', default=os.getenv('CUTFLOW_INSTANCE_ID'))
    args = parser.parse_args()
    if args.command == 'list':
        print(json.dumps({'entries': list_entries(args.artifact_dir)}, ensure_ascii=False))
        return 0
    if not args.confirm:
        print(json.dumps({'error': 'CONFIRMATION_REQUIRED'}, ensure_ascii=False))
        return 1
    try:
        if args.projects_db is None:
            raise InstanceError('INSTANCE_CONFIGURATION_MISSING')
        verify_expected(instance_components(projects=args.projects_db, artifacts=args.artifact_dir), args.instance_id)
        kind = remove_entry(args.artifact_dir, args.name, args.min_age_hours)
    except (ValueError, OSError) as exc:
        error = str(exc) if isinstance(exc, ValueError) else 'REMOVE_FAILED'
        print(json.dumps({'error': error}, ensure_ascii=False))
        return 1
    print(json.dumps({'name': args.name, 'kind': kind, 'removed': True}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
