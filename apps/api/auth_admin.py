"""Local-only operator commands for invitation-based accounts."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from .auth_store import AuthStore, INVITATION_TTL
from .instance_identity import _read_db, components, verify_expected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Manage the local CutFlow authentication database.')
    parser.add_argument('--db', type=Path, required=True, help='Path to the configured authentication SQLite file')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('init', help='Create or initialize the authentication database')
    commands.add_parser('create-account', help='Create an account and print its identifier')
    issue = commands.add_parser('issue-invitation', help='Print a one-time invitation for an existing account')
    issue.add_argument('account_id')
    issue.add_argument('--ttl', type=int, default=INVITATION_TTL, help='Lifetime in seconds; default 86400')
    revoke = commands.add_parser('revoke-invitations', help='Invalidate all unused invitations for an account')
    revoke.add_argument('account_id')
    audit = commands.add_parser('audit-events', help='Print recent authentication audit events as JSON lines')
    audit.add_argument('--limit', type=int, default=100, help='Maximum events, 1 to 1000')
    deactivate = commands.add_parser('deactivate-account', help='Disable an account and its sessions')
    deactivate.add_argument('account_id')
    commands.add_parser('purge-sessions', help='Delete expired or revoked session records')
    args = parser.parse_args(argv)
    if args.command != 'init' and not args.db.is_file():
        print('Authentication database does not exist; initialize it explicitly.', file=sys.stderr)
        return 2
    try:
        if args.db.is_file():
            marker = _read_db(args.db, 'auth')
            if marker is not None or os.getenv('CUTFLOW_INSTANCE_ID'):
                verify_expected(components(auth=args.db), os.getenv('CUTFLOW_INSTANCE_ID'))
        store = AuthStore(args.db)
        if args.command == 'init':
            print('Authentication database initialized.')
        elif args.command == 'create-account':
            print(store.create_account())
        elif args.command == 'issue-invitation':
            print(store.issue_invitation(args.account_id, args.ttl))
        elif args.command == 'revoke-invitations':
            print(store.revoke_invitations(args.account_id))
        elif args.command == 'audit-events':
            for event in store.audit_events(args.limit):
                print(json.dumps(event, ensure_ascii=False))
        elif args.command == 'deactivate-account':
            if not store.deactivate_account(args.account_id):
                print('Account not found or already inactive.', file=sys.stderr)
                return 1
            print('Account deactivated.')
        elif args.command == 'purge-sessions':
            print(store.prune_inactive_sessions())
    except (ValueError, sqlite3.Error, OSError) as exc:
        print(f'Authentication operation failed: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
