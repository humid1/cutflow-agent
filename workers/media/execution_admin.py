"""Inspect or explicitly resolve unconfirmed job executions on this trusted host."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'apps' / 'api'))
from local_jobs import LocalJobs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('list', help='List unconfirmed executions (contains internal tokens)')
    confirm = commands.add_parser('confirm-stopped', help='Record operator confirmation that an execution exited')
    confirm.add_argument('job_id')
    confirm.add_argument('token')
    args = parser.parse_args()
    jobs = LocalJobs(args.database)
    if args.command == 'list':
        print(json.dumps({'executions': jobs.unconfirmed_executions()}, ensure_ascii=False))
        return 0
    try:
        changed = jobs.confirm_execution_stopped(args.job_id, args.token)
    except ValueError as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps({'jobId': args.job_id, 'token': args.token, 'confirmed': changed}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
