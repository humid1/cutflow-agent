import secrets
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/api'))
from auth_store import AuthStore, LoginRateLimited, LOGIN_FAILURE_LIMIT, LOGIN_SOURCE_FAILURE_LIMIT


class AuthStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = AuthStore(Path(self.tmp.name) / 'auth.sqlite')
        self.first = self.store.create_account()
        self.second = self.store.create_account()

    def test_invitation_is_single_use_under_concurrency(self):
        invite = self.store.issue_invitation(self.first)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.store.redeem_invitation(invite), range(2)))
        sessions = [result for result in results if result is not None]
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]['accountId'], self.first)
        self.assertIsNone(self.store.redeem_invitation(invite))

    def test_revocation_of_pending_invites_does_not_revoke_sessions(self):
        session = self.store.redeem_invitation(self.store.issue_invitation(self.first))
        first = self.store.issue_invitation(self.first)
        second = self.store.issue_invitation(self.first)
        other = self.store.issue_invitation(self.second)
        self.assertEqual(self.store.revoke_invitations(self.first), 2)
        self.assertEqual(self.store.revoke_invitations(self.first), 0)
        self.assertIsNone(self.store.redeem_invitation(first))
        self.assertIsNone(self.store.redeem_invitation(second))
        self.assertEqual(self.store.authenticate(session['sessionToken']), self.first)
        self.assertEqual(self.store.redeem_invitation(other)['accountId'], self.second)
        self.assertEqual(self.store.redeem_invitation(self.store.issue_invitation(self.first))['accountId'], self.first)
        with self.assertRaises(ValueError):
            self.store.revoke_invitations('f' * 32)

    def test_revoke_racing_redemption_is_serialized(self):
        invite = self.store.issue_invitation(self.first)
        with ThreadPoolExecutor(max_workers=2) as pool:
            redeem = pool.submit(self.store.redeem_invitation, invite)
            revoke = pool.submit(self.store.revoke_invitations, self.first)
            session, count = redeem.result(), revoke.result()
        self.assertIn((session is not None, count), ((True, 0), (False, 1)))
        self.assertIsNone(self.store.redeem_invitation(invite))
        if session is not None:
            self.assertEqual(self.store.authenticate(session['sessionToken']), self.first)

    def test_login_failure_limit_is_shared_atomic_and_expires(self):
        invite = self.store.issue_invitation(self.first)
        other_store = AuthStore(self.store.database)
        def attempt(i):
            try:
                (self.store if i % 2 else other_store).redeem_invitation('invalid', enforce_rate_limit=True)
                return 'invalid'
            except LoginRateLimited:
                return 'limited'
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(attempt, range(LOGIN_FAILURE_LIMIT + 5)))
        self.assertEqual(results.count('invalid'), LOGIN_FAILURE_LIMIT)
        self.assertEqual(results.count('limited'), 5)
        with self.assertRaises(LoginRateLimited) as limited:
            other_store.redeem_invitation(invite, enforce_rate_limit=True)
        self.assertGreater(limited.exception.retry_after, 0)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT failures FROM login_failure_window').fetchone()[0], LOGIN_FAILURE_LIMIT)
            db.execute('UPDATE login_failure_window SET started_at=unixepoch()-300')
        self.assertEqual(other_store.redeem_invitation(invite, enforce_rate_limit=True)['accountId'], self.first)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT failures FROM login_failure_window').fetchone()[0], 0)

    def test_login_failure_limit_is_scoped_per_source(self):
        invite = self.store.issue_invitation(self.first)
        for _ in range(LOGIN_SOURCE_FAILURE_LIMIT):
            self.assertIsNone(self.store.redeem_invitation('invalid', enforce_rate_limit=True, source='192.0.2.1'))
        with self.assertRaises(LoginRateLimited):
            self.store.redeem_invitation(invite, enforce_rate_limit=True, source='192.0.2.1')
        with self.store.connect() as db:
            rows = db.execute('SELECT source_hash, failures FROM login_source_window').fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['failures'], LOGIN_SOURCE_FAILURE_LIMIT)
            self.assertEqual(len(rows[0]['source_hash']), 64)
            self.assertNotIn('192.0.2.1', rows[0]['source_hash'])
        self.assertEqual(self.store.redeem_invitation(invite, enforce_rate_limit=True, source='192.0.2.2')['accountId'],
                         self.first)
        second_invite = self.store.issue_invitation(self.first)
        with self.store.connect() as db:
            db.execute('UPDATE login_source_window SET started_at=unixepoch()-300')
        self.assertEqual(self.store.redeem_invitation(second_invite, enforce_rate_limit=True, source='192.0.2.1')['accountId'],
                         self.first)
        with self.store.connect() as db:
            row = db.execute('SELECT failures FROM login_source_window WHERE failures>0').fetchone()
            self.assertIsNone(row)

    def test_successful_login_does_not_reset_failures(self):
        self.assertIsNone(self.store.redeem_invitation('invalid', enforce_rate_limit=True))
        self.store.redeem_invitation(self.store.issue_invitation(self.first), enforce_rate_limit=True)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT failures FROM login_failure_window').fetchone()[0], 1)

    def test_prune_inactive_sessions_keeps_active_sessions(self):
        first = self.store.redeem_invitation(self.store.issue_invitation(self.first), enforce_rate_limit=True)
        self.assertTrue(self.store.revoke_session(first['sessionToken']))
        second = self.store.redeem_invitation(self.store.issue_invitation(self.first), enforce_rate_limit=True)
        with self.store.connect() as db:
            db.execute('UPDATE sessions SET expires_at=unixepoch()-1 WHERE revoked_at IS NULL')
        active = self.store.redeem_invitation(self.store.issue_invitation(self.first), enforce_rate_limit=True)
        self.assertEqual(self.store.prune_inactive_sessions(), 2)
        self.assertIsNone(self.store.authenticate(first['sessionToken']))
        self.assertIsNone(self.store.authenticate(second['sessionToken']))
        self.assertEqual(self.store.authenticate(active['sessionToken']), self.first)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM sessions').fetchone()[0], 1)

    def test_audit_records_events_without_secrets(self):
        invite = self.store.issue_invitation(self.first)
        self.assertIsNone(self.store.redeem_invitation('wrong', enforce_rate_limit=True))
        session = self.store.redeem_invitation(invite, enforce_rate_limit=True)
        self.store.issue_invitation(self.first)
        self.assertEqual(self.store.revoke_invitations(self.first), 1)
        self.assertTrue(self.store.revoke_session(session['sessionToken']))
        self.assertTrue(self.store.deactivate_account(self.first))
        events = self.store.audit_events()
        self.assertEqual([e['event'] for e in events[:6]], ['account_deactivated', 'session_revoked',
                         'invitations_revoked', 'invitation_issued', 'login_succeeded', 'login_failed'])
        self.assertEqual(events[2]['quantity'], 1)
        self.assertIsNone(events[5]['account_id'])
        self.assertEqual(events[4]['account_id'], self.first)
        serialized = repr(events)
        for secret in (invite, session['sessionToken'], session['csrfToken']):
            self.assertNotIn(secret, serialized)
        self.assertEqual(len(self.store.audit_events(2)), 2)
        with self.assertRaises(ValueError):
            self.store.audit_events(0)

    def test_audit_failure_rolls_back_invitation_redemption_and_rotation(self):
        old = self.store.redeem_invitation(self.store.issue_invitation(self.first))
        invite = self.store.issue_invitation(self.second)
        with self.store.connect() as db:
            db.execute("CREATE TRIGGER reject_login_audit BEFORE INSERT ON auth_audit_events "
                       "WHEN NEW.event='login_succeeded' BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.redeem_invitation(invite, previous_session=old['sessionToken'])
        self.assertEqual(self.store.authenticate(old['sessionToken']), self.first)
        with self.store.connect() as db:
            db.execute('DROP TRIGGER reject_login_audit')
        self.assertEqual(self.store.redeem_invitation(invite)['accountId'], self.second)

    def test_expiry_and_csrf_are_enforced(self):
        invite = self.store.issue_invitation(self.first)
        session = self.store.redeem_invitation(invite)
        token, csrf = session['sessionToken'], session['csrfToken']
        self.assertEqual(self.store.authenticate(token), self.first)
        self.assertEqual(self.store.authenticate(token, csrf, require_csrf=True), self.first)
        self.assertIsNone(self.store.authenticate(token, require_csrf=True))
        self.assertIsNone(self.store.authenticate(token, secrets.token_urlsafe(32), require_csrf=True))
        with self.store.connect() as db:
            db.execute('UPDATE sessions SET expires_at=unixepoch()-1')
        self.assertIsNone(self.store.authenticate(token, csrf, require_csrf=True))
        expired = self.store.issue_invitation(self.first)
        with self.store.connect() as db:
            db.execute('UPDATE invitations SET expires_at=unixepoch()-1 WHERE used_at IS NULL')
        self.assertIsNone(self.store.redeem_invitation(expired))

    def test_tokens_are_not_persisted_in_plaintext(self):
        invite = self.store.issue_invitation(self.first)
        session = self.store.redeem_invitation(invite)
        with self.store.connect() as db:
            data = '\n'.join(db.iterdump())
        for value in (invite, session['sessionToken'], session['csrfToken']):
            self.assertNotIn(value, data)

    def test_failed_session_insert_does_not_consume_invitation(self):
        existing = self.store.redeem_invitation(self.store.issue_invitation(self.first))
        invite = self.store.issue_invitation(self.first)
        with patch('auth_store.secrets.token_urlsafe', side_effect=[existing['sessionToken'], secrets.token_urlsafe(32)]):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.redeem_invitation(invite)
        self.assertEqual(self.store.redeem_invitation(invite)['accountId'], self.first)

    def test_rotation_rolls_back_if_session_creation_fails(self):
        old = self.store.redeem_invitation(self.store.issue_invitation(self.first))
        invite = self.store.issue_invitation(self.second)
        with patch('auth_store.secrets.token_urlsafe', side_effect=[old['sessionToken'], secrets.token_urlsafe(32)]):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.redeem_invitation(invite, previous_session=old['sessionToken'])
        self.assertEqual(self.store.authenticate(old['sessionToken']), self.first)
        new = self.store.redeem_invitation(invite, previous_session=old['sessionToken'])
        self.assertIsNone(self.store.authenticate(old['sessionToken']))
        self.assertEqual(self.store.authenticate(new['sessionToken']), self.second)

    def test_revocation_and_deactivation_disable_access(self):
        session = self.store.redeem_invitation(self.store.issue_invitation(self.first))
        other = self.store.redeem_invitation(self.store.issue_invitation(self.first))
        pending = self.store.issue_invitation(self.first)
        self.assertTrue(self.store.revoke_session(session['sessionToken']))
        self.assertFalse(self.store.revoke_session(session['sessionToken']))
        self.assertIsNone(self.store.authenticate(session['sessionToken']))
        self.assertTrue(self.store.deactivate_account(self.first))
        self.assertIsNone(self.store.authenticate(other['sessionToken']))
        self.assertIsNone(self.store.redeem_invitation(pending))
        self.assertFalse(self.store.deactivate_account(self.first))

    def test_deactivation_racing_redemption_cannot_leave_valid_session(self):
        invite = self.store.issue_invitation(self.first)
        with ThreadPoolExecutor(max_workers=2) as pool:
            redeem = pool.submit(self.store.redeem_invitation, invite)
            deactivate = pool.submit(self.store.deactivate_account, self.first)
            session = redeem.result()
            self.assertTrue(deactivate.result())
        if session is not None:
            self.assertIsNone(self.store.authenticate(session['sessionToken']))
        self.assertIsNone(self.store.redeem_invitation(invite))

    def test_ownership_is_immutable_and_denies_unknown_resources(self):
        resource = 'a' * 32
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda account: self.store.bind_resource(account, 'project', resource),
                                    (self.first, self.second)))
        self.assertEqual(results.count(True), 1)
        winner = self.first if results[0] else self.second
        loser = self.second if results[0] else self.first
        self.assertTrue(self.store.bind_resource(winner, 'project', resource))
        self.assertFalse(self.store.bind_resource(loser, 'project', resource))
        self.assertTrue(self.store.owns(winner, 'project', resource))
        self.assertFalse(self.store.owns(loser, 'project', resource))
        self.assertFalse(self.store.owns(winner, 'upload', resource))
        self.assertFalse(self.store.owns(winner, 'project', 'bad-id'))
        self.assertTrue(self.store.deactivate_account(winner))
        self.assertFalse(self.store.owns(winner, 'project', resource))
        self.assertFalse(self.store.bind_resource(loser, 'project', resource))

    def test_each_resource_kind_requires_the_same_active_owner(self):
        resources = {'project': 'a' * 32, 'upload': 'b' * 32, 'job': 'c' * 32}
        for kind, resource in resources.items():
            with self.subTest(kind=kind):
                self.assertFalse(self.store.owns(self.first, kind, resource))
                self.assertTrue(self.store.bind_resource(self.first, kind, resource))
                self.assertTrue(self.store.owns(self.first, kind, resource))
                self.assertFalse(self.store.owns(self.second, kind, resource))

    def test_invalid_values_fail_without_authenticating(self):
        self.assertIsNone(self.store.redeem_invitation('invalid'))
        self.assertIsNone(self.store.authenticate('x' * 100000))
        self.assertFalse(self.store.revoke_session('invalid'))
        for ttl in (0, -1, True, 999999999):
            with self.subTest(ttl=ttl), self.assertRaises(ValueError):
                self.store.issue_invitation(self.first, ttl)
        with self.assertRaises(ValueError):
            self.store.bind_resource(self.first, 'path', 'a' * 32)
        self.assertFalse(self.store.owns(self.first, [], 'a' * 32))
