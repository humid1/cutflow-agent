import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apps.api.auth_store import AuthStore


class AuthAdminTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'auth.sqlite'
        env = patch.dict(os.environ, {'CUTFLOW_INSTANCE_ID': '', 'CUTFLOW_RECOVERY_ID': ''})
        env.start()
        self.addCleanup(env.stop)

    def command(self, *args):
        return subprocess.run([sys.executable, '-m', 'apps.api.auth_admin', '--db', str(self.db), *args],
                              capture_output=True, text=True, timeout=10)

    def test_local_account_lifecycle(self):
        self.assertEqual(self.command('create-account').returncode, 2)
        self.assertFalse(self.db.exists())
        self.assertEqual(self.command('init').returncode, 0)
        account = self.command('create-account').stdout.strip()
        self.assertEqual(len(account), 32)
        invite = self.command('issue-invitation', account).stdout.strip()
        store = AuthStore(self.db)
        session = store.redeem_invitation(invite)
        self.assertEqual(session['accountId'], account)
        pending = self.command('issue-invitation', account).stdout.strip()
        self.assertEqual(self.command('revoke-invitations', account).stdout.strip(), '1')
        self.assertIsNone(store.redeem_invitation(pending))
        self.assertEqual(store.authenticate(session['sessionToken']), account)
        self.assertEqual(self.command('deactivate-account', account).returncode, 0)
        self.assertIsNone(store.authenticate(session['sessionToken']))
        self.assertNotEqual(self.command('issue-invitation', account).returncode, 0)
        self.assertNotEqual(self.command('deactivate-account', account).returncode, 0)
        events = [json.loads(line) for line in self.command('audit-events', '--limit', '2').stdout.splitlines()]
        self.assertEqual([event['event'] for event in events], ['account_deactivated', 'invitations_revoked'])
        self.assertTrue(all(event['account_id'] == account for event in events))
        self.assertNotEqual(self.command('audit-events', '--limit', '0').returncode, 0)

    def test_purge_sessions_removes_revoked_rows(self):
        self.assertEqual(self.command('init').returncode, 0)
        account = self.command('create-account').stdout.strip()
        invite = self.command('issue-invitation', account).stdout.strip()
        store = AuthStore(self.db)
        session = store.redeem_invitation(invite)
        self.assertTrue(store.revoke_session(session['sessionToken']))
        self.assertEqual(self.command('purge-sessions').stdout.strip(), '1')
        self.assertEqual(self.command('purge-sessions').stdout.strip(), '0')
        self.assertIsNone(store.authenticate(session['sessionToken']))

    def test_invalid_lifetime_does_not_issue(self):
        self.assertEqual(self.command('init').returncode, 0)
        account = self.command('create-account').stdout.strip()
        result = self.command('issue-invitation', account, '--ttl', '0')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '')
        with AuthStore(self.db).connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM invitations').fetchone()[0], 0)
