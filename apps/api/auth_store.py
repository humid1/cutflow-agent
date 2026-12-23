"""Internal invitation, session and ownership primitives; not an HTTP security boundary."""
from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path

INVITATION_TTL = 24 * 60 * 60
SESSION_TTL = 7 * 24 * 60 * 60
MAX_INVITATION_TTL = 7 * 24 * 60 * 60
MAX_SESSION_TTL = 30 * 24 * 60 * 60
RESOURCE_KINDS = frozenset({'project', 'upload', 'job'})
LOGIN_FAILURE_LIMIT = 10
LOGIN_FAILURE_WINDOW = 300
LOGIN_SOURCE_FAILURE_LIMIT = 3


class LoginRateLimited(Exception):
    def __init__(self, retry_after: int):
        self.retry_after = retry_after
        super().__init__('Login temporarily rate limited')


def _token_digest(token: object) -> str | None:
    if not isinstance(token, str) or re.fullmatch(r'[A-Za-z0-9_-]{43}', token) is None:
        return None
    return hashlib.sha256(token.encode('ascii')).hexdigest()


def _id_valid(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{32}', value) is not None


def _ttl(value: int, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError('Invalid lifetime')
    return value


class AuthStore:
    def __init__(self, database: Path):
        self.database = database
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY, active INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL DEFAULT (unixepoch())
                );
                CREATE TABLE IF NOT EXISTS invitations (
                    token_hash TEXT PRIMARY KEY, account_id TEXT NOT NULL,
                    expires_at INTEGER NOT NULL, used_at INTEGER,
                    FOREIGN KEY (account_id) REFERENCES accounts(id)
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY, account_id TEXT NOT NULL, csrf_hash TEXT NOT NULL,
                    expires_at INTEGER NOT NULL, revoked_at INTEGER,
                    FOREIGN KEY (account_id) REFERENCES accounts(id)
                );
                CREATE TABLE IF NOT EXISTS auth_audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, occurred_at INTEGER NOT NULL DEFAULT (unixepoch()),
                    event TEXT NOT NULL, account_id TEXT, quantity INTEGER
                );
                CREATE TABLE IF NOT EXISTS login_failure_window (
                    id INTEGER PRIMARY KEY CHECK (id=1), started_at INTEGER NOT NULL, failures INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS login_source_window (
                    source_hash TEXT PRIMARY KEY, started_at INTEGER NOT NULL, failures INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS resource_owners (
                    kind TEXT NOT NULL, resource_id TEXT NOT NULL, account_id TEXT NOT NULL,
                    PRIMARY KEY (kind, resource_id), FOREIGN KEY (account_id) REFERENCES accounts(id)
                );
                CREATE INDEX IF NOT EXISTS sessions_account_idx ON sessions(account_id);
                CREATE INDEX IF NOT EXISTS resources_account_idx ON resource_owners(account_id, kind);
            ''')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA secure_delete=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _audit(db, event: str, account_id: str | None = None, quantity: int | None = None) -> None:
        db.execute('INSERT INTO auth_audit_events (event, account_id, quantity) VALUES (?, ?, ?)',
                   (event, account_id, quantity))

    def audit_events(self, limit: int = 100) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('Invalid audit limit')
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                'SELECT id, occurred_at, event, account_id, quantity FROM auth_audit_events ORDER BY id DESC LIMIT ?',
                (limit,)).fetchall()]

    def create_account(self) -> str:
        account_id = uuid.uuid4().hex
        with self.connect() as db:
            db.execute('INSERT INTO accounts (id) VALUES (?)', (account_id,))
            self._audit(db, 'account_created', account_id)
        return account_id

    def issue_invitation(self, account_id: str, ttl: int = INVITATION_TTL) -> str:
        _ttl(ttl, MAX_INVITATION_TTL)
        if not _id_valid(account_id):
            raise ValueError('Invalid account')
        token = secrets.token_urlsafe(32)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM accounts WHERE id=? AND active=1', (account_id,)).fetchone():
                raise ValueError('Account unavailable')
            db.execute('INSERT INTO invitations (token_hash, account_id, expires_at) VALUES (?, ?, unixepoch()+?)',
                       (_token_digest(token), account_id, ttl))
            self._audit(db, 'invitation_issued', account_id)
        return token

    def revoke_invitations(self, account_id: str) -> int:
        """Invalidate every outstanding invitation for an account in one transaction."""
        if not _id_valid(account_id):
            raise ValueError('Invalid account')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM accounts WHERE id=?', (account_id,)).fetchone() is None:
                raise ValueError('Account unavailable')
            count = db.execute('DELETE FROM invitations WHERE account_id=? AND used_at IS NULL',
                               (account_id,)).rowcount
            self._audit(db, 'invitations_revoked', account_id, count)
            return count

    def redeem_invitation(self, token: str, session_ttl: int = SESSION_TTL,
                          previous_session: str | None = None, enforce_rate_limit: bool = False,
                          source: str | None = None) -> dict | None:
        _ttl(session_ttl, MAX_SESSION_TTL)
        digest = _token_digest(token)
        if digest is None and not enforce_rate_limit:
            return None
        source_digest = (hashlib.sha256(('login-source:' + source).encode('utf-8')).hexdigest()
                         if enforce_rate_limit and isinstance(source, str) and source else None)
        session, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if enforce_rate_limit:
                now = db.execute('SELECT unixepoch()').fetchone()[0]
                window = db.execute('SELECT started_at, failures FROM login_failure_window WHERE id=1').fetchone()
                if (window is not None and now < window['started_at'] + LOGIN_FAILURE_WINDOW
                        and window['failures'] >= LOGIN_FAILURE_LIMIT):
                    raise LoginRateLimited(max(1, window['started_at'] + LOGIN_FAILURE_WINDOW - now))
                source_window = (db.execute('SELECT started_at, failures FROM login_source_window WHERE source_hash=?',
                                            (source_digest,)).fetchone() if source_digest is not None else None)
                if (source_window is not None and now < source_window['started_at'] + LOGIN_FAILURE_WINDOW
                        and source_window['failures'] >= LOGIN_SOURCE_FAILURE_LIMIT):
                    raise LoginRateLimited(max(1, source_window['started_at'] + LOGIN_FAILURE_WINDOW - now))
                if window is None or now >= window['started_at'] + LOGIN_FAILURE_WINDOW:
                    db.execute('INSERT INTO login_failure_window (id, started_at, failures) VALUES (1, ?, 0) '
                               'ON CONFLICT(id) DO UPDATE SET started_at=excluded.started_at, failures=0', (now,))
                if source_digest is not None:
                    db.execute('DELETE FROM login_source_window WHERE started_at <= ?', (now - LOGIN_FAILURE_WINDOW,))
                    if source_window is None or now >= source_window['started_at'] + LOGIN_FAILURE_WINDOW:
                        db.execute('INSERT INTO login_source_window (source_hash, started_at, failures) VALUES (?, ?, 0) '
                                   'ON CONFLICT(source_hash) DO UPDATE SET started_at=excluded.started_at, failures=0',
                                   (source_digest, now))
            invite = db.execute('SELECT i.account_id FROM invitations i JOIN accounts a ON a.id=i.account_id '
                                'WHERE i.token_hash=? AND i.used_at IS NULL AND i.expires_at>unixepoch() AND a.active=1',
                                (digest,)).fetchone()
            if invite is None:
                if enforce_rate_limit:
                    db.execute('UPDATE login_failure_window SET failures=failures+1 WHERE id=1')
                    if source_digest is not None:
                        db.execute('UPDATE login_source_window SET failures=failures+1 WHERE source_hash=?',
                                   (source_digest,))
                    self._audit(db, 'login_failed')
                return None
            previous_digest = _token_digest(previous_session)
            if previous_digest is not None:
                db.execute('UPDATE sessions SET revoked_at=unixepoch() WHERE token_hash=? AND revoked_at IS NULL',
                           (previous_digest,))
            db.execute('UPDATE invitations SET used_at=unixepoch() WHERE token_hash=?', (digest,))
            db.execute('INSERT INTO sessions (token_hash, account_id, csrf_hash, expires_at) VALUES (?, ?, ?, unixepoch()+?)',
                       (_token_digest(session), invite['account_id'], _token_digest(csrf), session_ttl))
            self._audit(db, 'login_succeeded', invite['account_id'])
            expires_at = db.execute('SELECT expires_at FROM sessions WHERE token_hash=?', (_token_digest(session),)).fetchone()[0]
            return {'accountId': invite['account_id'], 'sessionToken': session, 'csrfToken': csrf, 'expiresAt': expires_at}

    def authenticate(self, token: str, csrf_token: str | None = None, require_csrf: bool = False) -> str | None:
        digest = _token_digest(token)
        csrf_digest = _token_digest(csrf_token) if require_csrf else None
        if digest is None or (require_csrf and csrf_digest is None):
            return None
        with self.connect() as db:
            row = db.execute('SELECT s.account_id, s.csrf_hash FROM sessions s JOIN accounts a ON a.id=s.account_id '
                             'WHERE s.token_hash=? AND s.revoked_at IS NULL AND s.expires_at>unixepoch() AND a.active=1',
                             (digest,)).fetchone()
        if row is None or (require_csrf and not secrets.compare_digest(row['csrf_hash'], csrf_digest)):
            return None
        return row['account_id']

    def revoke_session(self, token: str) -> bool:
        digest = _token_digest(token)
        if digest is None:
            return False
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT account_id FROM sessions WHERE token_hash=? AND revoked_at IS NULL',
                             (digest,)).fetchone()
            if row is None:
                return False
            db.execute('UPDATE sessions SET revoked_at=unixepoch() WHERE token_hash=?', (digest,))
            self._audit(db, 'session_revoked', row['account_id'])
            return True

    def prune_inactive_sessions(self) -> int:
        """Remove expired or already-revoked session token hashes."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            return db.execute('DELETE FROM sessions WHERE revoked_at IS NOT NULL OR expires_at<=unixepoch()').rowcount

    def deactivate_account(self, account_id: str) -> bool:
        if not _id_valid(account_id):
            return False
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            changed = db.execute('UPDATE accounts SET active=0 WHERE id=? AND active=1', (account_id,)).rowcount
            if changed:
                db.execute('UPDATE sessions SET revoked_at=COALESCE(revoked_at,unixepoch()) WHERE account_id=?', (account_id,))
                self._audit(db, 'account_deactivated', account_id)
            return changed == 1

    def bind_resource(self, account_id: str, kind: str, resource_id: str) -> bool:
        """Bind once; existing ownership is immutable. Callers must coordinate resource creation."""
        if not _id_valid(account_id) or not isinstance(kind, str) or kind not in RESOURCE_KINDS or not _id_valid(resource_id):
            raise ValueError('Invalid resource binding')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM accounts WHERE id=? AND active=1', (account_id,)).fetchone():
                return False
            existing = db.execute('SELECT account_id FROM resource_owners WHERE kind=? AND resource_id=?',
                                  (kind, resource_id)).fetchone()
            if existing:
                return existing['account_id'] == account_id
            db.execute('INSERT INTO resource_owners (kind, resource_id, account_id) VALUES (?, ?, ?)',
                       (kind, resource_id, account_id))
            return True

    def owns(self, account_id: str, kind: str, resource_id: str) -> bool:
        if not _id_valid(account_id) or not isinstance(kind, str) or kind not in RESOURCE_KINDS or not _id_valid(resource_id):
            return False
        with self.connect() as db:
            return db.execute('SELECT 1 FROM resource_owners r JOIN accounts a ON a.id=r.account_id '
                              'WHERE r.kind=? AND r.resource_id=? AND r.account_id=? AND a.active=1',
                              (kind, resource_id, account_id)).fetchone() is not None
