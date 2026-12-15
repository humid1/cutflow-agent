"""Run the development queue lease recovery loop on a single host."""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'apps' / 'api'))
from local_jobs import LocalJobs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--interval', type=float, default=15)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    if args.interval <= 0:
        parser.error('Interval must be positive')
    jobs = LocalJobs(args.database)
    while True:
        jobs.reap()
        if args.once:
            break
        time.sleep(args.interval)


if __name__ == '__main__':
    main()
