"""Single-host SQLite task-lease prototype; not the production PostgreSQL queue."""
from __future__ import annotations

import json
import hashlib
import re
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
if __package__:
    from .owner_scope import require_owner_or_legacy, scoped_key, valid_owner
else:
    from owner_scope import require_owner_or_legacy, scoped_key, valid_owner


def require_stopped(db, job_id: str) -> None:
    if db.execute('SELECT 1 FROM job_executions WHERE job_id=? AND stopped_at IS NULL LIMIT 1',
                  (job_id,)).fetchone():
        raise ValueError('EXECUTION_NOT_STOPPED')


def validate_trace_id(trace_id: str | None) -> None:
    if trace_id is not None and (not isinstance(trace_id, str) or re.fullmatch(r'[0-9a-f]{32}', trace_id) is None):
        raise ValueError('INVALID_TRACE')


def _retry_context_hashes(context: dict | None, legacy_versions: tuple[str, ...]) -> tuple[str, set[str]]:
    if context is not None and not isinstance(context, dict):
        raise ValueError('INVALID_JOB')
    context = context or {}
    def digest(value):
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                         separators=(',', ':')).encode('utf-8')).hexdigest()
    current = digest(context)
    accepted = {current}
    if 'renderVersion' not in context:
        accepted.update(digest({**context, 'renderVersion': version}) for version in legacy_versions)
    return current, accepted


class LocalJobs:
    def __init__(self, database: Path):
        self.database = database
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('''CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
                state TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
                token TEXT, lease_until INTEGER, result TEXT,
                created INTEGER NOT NULL DEFAULT (unixepoch()), trace_id TEXT)''')
            db.execute('''CREATE TABLE IF NOT EXISTS job_requests (
                request_key TEXT PRIMARY KEY, request_hash TEXT NOT NULL, job_id TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS job_deduplication (
                dedupe_key TEXT PRIMARY KEY, job_id TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS job_retries (
                original_job_id TEXT PRIMARY KEY, retry_job_id TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS job_retry_requests (
                request_key PRIMARY KEY, original_job_id TEXT NOT NULL, retry_job_id TEXT NOT NULL, request_hash TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS job_executions (
                job_id TEXT NOT NULL, token TEXT NOT NULL, stopped_at INTEGER,
                PRIMARY KEY (job_id, token))''')
            db.execute('''CREATE TABLE IF NOT EXISTS job_attempts (
                job_id TEXT NOT NULL, attempt INTEGER NOT NULL, started_at INTEGER NOT NULL,
                finished_at INTEGER, outcome TEXT NOT NULL, stage TEXT NOT NULL, code TEXT,
                PRIMARY KEY (job_id, attempt))''')
            db.execute('''CREATE TABLE IF NOT EXISTS job_stage_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, attempt INTEGER NOT NULL,
                stage TEXT NOT NULL, entered_at INTEGER NOT NULL)''')
            if 'stop_source' not in {row['name'] for row in db.execute('PRAGMA table_info(job_executions)')}:
                db.execute('ALTER TABLE job_executions ADD COLUMN stop_source TEXT')
            # A previously running worker has not acknowledged stopping, even if its lease expires.
            db.execute("INSERT OR IGNORE INTO job_executions (job_id, token) "
                       "SELECT id, COALESCE(token, 'legacy-unknown-' || id) FROM jobs WHERE state='RUNNING'")
            if 'available_at' not in {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}:
                db.execute('ALTER TABLE jobs ADD COLUMN available_at INTEGER NOT NULL DEFAULT 0')
            if 'stage' not in {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}:
                db.execute("ALTER TABLE jobs ADD COLUMN stage TEXT NOT NULL DEFAULT 'queued'")
                db.execute("UPDATE jobs SET stage=CASE state WHEN 'RUNNING' THEN 'starting' WHEN 'SUCCEEDED' THEN 'completed' "
                           "WHEN 'FAILED' THEN 'failed' WHEN 'CANCELLED' THEN 'cancelled' ELSE 'queued' END")
            if 'owner_id' not in {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}:
                db.execute('ALTER TABLE jobs ADD COLUMN owner_id TEXT')
            if 'finished_at' not in {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}:
                db.execute('ALTER TABLE jobs ADD COLUMN finished_at INTEGER')
            if 'trace_id' not in {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}:
                db.execute('ALTER TABLE jobs ADD COLUMN trace_id TEXT')
            db.execute('CREATE INDEX IF NOT EXISTS jobs_owner_idx ON jobs(owner_id, id)')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA secure_delete=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, kind: str, payload: dict, request_key: str | None = None, dedupe_key: str | None = None,
               reusable=None, owner_id: str | None = None, trace_id: str | None = None,
               preserve_unusable=None) -> str:
        if kind not in ('analyze', 'preview', 'export'):
            raise ValueError('Unsupported job type')
        require_owner_or_legacy(owner_id)
        validate_trace_id(trace_id)
        project_scope = payload.get('projectId') if kind in ('preview', 'export') and isinstance(payload, dict) else None
        suffix = ':' + project_scope if valid_owner(project_scope) else ''
        request_key = scoped_key(request_key, owner_id, 'job-request:' + kind + suffix)
        dedupe_key = scoped_key(dedupe_key, owner_id, 'job-deduplication:' + kind + suffix)
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        digest = hashlib.sha256((kind + '\n' + encoded).encode('utf-8')).hexdigest()
        job_id = uuid.uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            def check_reusable(row):
                if row and row['state'] == 'SUCCEEDED' and reusable is not None:
                    job = dict(row)
                    job['result'] = json.loads(job['result']) if job['result'] else None
                    if not reusable(job):
                        if preserve_unusable is None or not preserve_unusable(job):
                            db.execute("UPDATE jobs SET state='FAILED', stage='failed', result=? WHERE id=? AND state='SUCCEEDED'",
                                       (json.dumps({'stage': 'artifact_missing'}), row['id']))
                        return False
                return bool(row and row['state'] in ('QUEUED', 'RUNNING', 'SUCCEEDED'))
            if request_key is not None:
                old = db.execute('SELECT * FROM job_requests WHERE request_key=?', (request_key,)).fetchone()
                if old:
                    if old['request_hash'] != digest:
                        raise ValueError('IDEMPOTENCY_CONFLICT')
                    previous = db.execute('SELECT * FROM jobs WHERE id=?', (old['job_id'],)).fetchone()
                    if previous is None or previous['owner_id'] != owner_id:
                        raise ValueError('IDEMPOTENCY_CONFLICT')
                    check_reusable(previous)
                    return old['job_id']
            if dedupe_key is not None:
                existing = db.execute('SELECT j.* FROM job_deduplication d JOIN jobs j ON j.id=d.job_id WHERE d.dedupe_key=?', (dedupe_key,)).fetchone()
                if existing is not None and existing['owner_id'] != owner_id:
                    raise ValueError('IDEMPOTENCY_CONFLICT')
                if check_reusable(existing):
                    if request_key is not None:
                        db.execute('INSERT INTO job_requests VALUES (?, ?, ?)', (request_key, digest, existing['id']))
                    return existing['id']
                if existing is not None:
                    require_stopped(db, existing['id'])
            db.execute('INSERT INTO jobs (id, kind, payload, state, owner_id, trace_id) VALUES (?, ?, ?, ?, ?, ?)',
                       (job_id, kind, encoded, 'QUEUED', owner_id, trace_id))
            if request_key is not None:
                db.execute('INSERT INTO job_requests VALUES (?, ?, ?)', (request_key, digest, job_id))
            if dedupe_key is not None:
                db.execute('INSERT OR REPLACE INTO job_deduplication VALUES (?, ?)', (dedupe_key, job_id))
        return job_id

    def retry_source(self, job_id: str, owner_id: str | None = None) -> dict | None:
        """Private task data for server-side validation; never return it to a client."""
        require_owner_or_legacy(owner_id)
        with self.connect() as db:
            row = db.execute('SELECT kind, payload FROM jobs WHERE id=? AND (? IS NULL OR owner_id=?)',
                             (job_id, owner_id, owner_id)).fetchone()
        if row is None:
            return None
        payload = json.loads(row['payload'])
        if not isinstance(payload, dict):
            raise ValueError('INVALID_JOB')
        return {'kind': row['kind'], 'payload': payload}

    def retry(self, job_id: str, request_key: str, expected: dict, owner_id: str | None = None,
              dedupe_key: str | None = None, reusable=None, request_context: dict | None = None,
              next_payload: dict | None = None, trace_id: str | None = None, preserve_unusable=None,
              legacy_context_versions: tuple[str, ...] = ()) -> str:
        """Create one successor for a terminal, fully stopped job under the job write lock."""
        require_owner_or_legacy(owner_id)
        validate_trace_id(trace_id)
        if not isinstance(expected, dict) or not isinstance(expected.get('payload'), dict):
            raise ValueError('INVALID_JOB')
        key = scoped_key(request_key, owner_id, 'job-retry')
        if key is None:
            raise ValueError('Invalid key')
        context_hash, accepted_hashes = _retry_context_hashes(request_context, legacy_context_versions)
        payload = expected['payload']
        kind = expected.get('kind')
        if kind not in ('analyze', 'preview', 'export'):
            raise ValueError('INVALID_JOB')
        if next_payload is not None and not isinstance(next_payload, dict):
            raise ValueError('INVALID_JOB')
        successor_payload = next_payload if next_payload is not None else payload
        successor_encoded = (json.dumps(next_payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                             if next_payload is not None else None)
        project_id = payload.get('projectId') if kind in ('preview', 'export') else None
        suffix = ':' + project_id if valid_owner(project_id) else ''
        dedupe = scoped_key(dedupe_key, owner_id, 'job-deduplication:' + str(kind) + suffix)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            original = db.execute('SELECT * FROM jobs WHERE id=? AND (? IS NULL OR owner_id=?)',
                                  (job_id, owner_id, owner_id)).fetchone()
            if original is None:
                raise ValueError('JOB_NOT_FOUND')
            if original['owner_id'] != owner_id or original['kind'] != kind or json.loads(original['payload']) != payload:
                raise ValueError('INVALID_JOB')
            request = db.execute('SELECT original_job_id, retry_job_id, request_hash FROM job_retry_requests WHERE request_key=?',
                                 (key,)).fetchone()
            if request and (request['original_job_id'] != job_id or request['request_hash'] not in accepted_hashes):
                raise ValueError('IDEMPOTENCY_CONFLICT')
            if original['state'] not in ('FAILED', 'CANCELLED'):
                raise ValueError('JOB_NOT_RETRYABLE')
            previous = db.execute('SELECT retry_job_id FROM job_retries WHERE original_job_id=?', (job_id,)).fetchone()
            if request and not previous:
                raise ValueError('INVALID_JOB')
            if request or previous:
                retry_id = request['retry_job_id'] if request else previous['retry_job_id']
                successor = db.execute('SELECT owner_id FROM jobs WHERE id=?', (retry_id,)).fetchone()
                if successor is None or successor['owner_id'] != owner_id or (previous and previous['retry_job_id'] != retry_id):
                    raise ValueError('INVALID_JOB')
                if request is None:
                    db.execute('INSERT INTO job_retry_requests VALUES (?, ?, ?, ?)', (key, job_id, retry_id, context_hash))
                return retry_id
            require_stopped(db, job_id)
            retry_id = None
            if dedupe is not None:
                existing = db.execute('SELECT j.* FROM job_deduplication d JOIN jobs j ON j.id=d.job_id '
                                      'WHERE d.dedupe_key=?', (dedupe,)).fetchone()
                if existing and (existing['owner_id'] != owner_id or existing['kind'] != kind or
                                 json.loads(existing['payload']) != successor_payload):
                    raise ValueError('IDEMPOTENCY_CONFLICT')
                if existing and existing['state'] in ('QUEUED', 'RUNNING', 'SUCCEEDED'):
                    candidate = dict(existing)
                    candidate['result'] = json.loads(candidate['result']) if candidate['result'] else None
                    if existing['state'] != 'SUCCEEDED' or (reusable is not None and reusable(candidate)):
                        retry_id = existing['id']
                    else:
                        if preserve_unusable is None or not preserve_unusable(candidate):
                            db.execute("UPDATE jobs SET state='FAILED', stage='failed', result=? WHERE id=? AND state='SUCCEEDED'",
                                       (json.dumps({'stage': 'artifact_missing'}), existing['id']))
                if existing is not None and retry_id is None:
                    require_stopped(db, existing['id'])
            if retry_id is None:
                retry_id = uuid.uuid4().hex
                encoded = successor_encoded if successor_encoded is not None else original['payload']
                successor_trace = trace_id if trace_id is not None else original['trace_id']
                db.execute('INSERT INTO jobs (id,kind,payload,state,owner_id,trace_id) VALUES (?,?,?,?,?,?)',
                           (retry_id, kind, encoded, 'QUEUED', owner_id, successor_trace))
                if dedupe is not None:
                    db.execute('INSERT OR REPLACE INTO job_deduplication VALUES (?, ?)', (dedupe, retry_id))
            db.execute('INSERT INTO job_retries VALUES (?, ?)', (job_id, retry_id))
            db.execute('INSERT INTO job_retry_requests VALUES (?, ?, ?, ?)', (key, job_id, retry_id, context_hash))
            return retry_id

    def replay_retry(self, job_id: str, request_key: str, expected: dict, owner_id: str | None = None,
                     request_context: dict | None = None, legacy_context_versions: tuple[str, ...] = ()) -> str | None:
        """Return a previously committed retry without creating or reauthorizing work."""
        require_owner_or_legacy(owner_id)
        key = scoped_key(request_key, owner_id, 'job-retry')
        if key is None or not isinstance(expected, dict) or not isinstance(expected.get('payload'), dict):
            raise ValueError('INVALID_JOB')
        _, accepted_hashes = _retry_context_hashes(request_context, legacy_context_versions)
        with self.connect() as db:
            db.execute('BEGIN')
            request = db.execute('SELECT original_job_id, retry_job_id, request_hash FROM job_retry_requests '
                                 'WHERE request_key=?', (key,)).fetchone()
            if request is None:
                return None
            if request['original_job_id'] != job_id or request['request_hash'] not in accepted_hashes:
                raise ValueError('IDEMPOTENCY_CONFLICT')
            original = db.execute('SELECT kind, payload, state, owner_id FROM jobs WHERE id=?', (job_id,)).fetchone()
            if original is None or original['owner_id'] != owner_id:
                raise ValueError('JOB_NOT_FOUND')
            if (original['kind'] != expected.get('kind') or json.loads(original['payload']) != expected['payload']
                    or original['state'] not in ('FAILED', 'CANCELLED')):
                raise ValueError('INVALID_JOB')
            previous = db.execute('SELECT retry_job_id FROM job_retries WHERE original_job_id=?', (job_id,)).fetchone()
            successor = db.execute('SELECT kind, owner_id, payload FROM jobs WHERE id=?', (request['retry_job_id'],)).fetchone()
            if (previous is None or previous['retry_job_id'] != request['retry_job_id'] or successor is None
                    or successor['owner_id'] != owner_id or successor['kind'] != original['kind']):
                raise ValueError('INVALID_JOB')
            successor_payload = json.loads(successor['payload'])
            if not isinstance(successor_payload, dict):
                raise ValueError('INVALID_JOB')
            original_payload = expected['payload']
            if original['kind'] in ('preview', 'export'):
                original_payload = {key: value for key, value in original_payload.items() if key != 'renderVersion'}
                successor_payload = {key: value for key, value in successor_payload.items() if key != 'renderVersion'}
            if successor_payload != original_payload:
                raise ValueError('INVALID_JOB')
            return request['retry_job_id']

    def owned_by(self, job_id: str, owner_id: str) -> bool:
        if not valid_owner(job_id) or not valid_owner(owner_id):
            return False
        with self.connect() as db:
            return db.execute('SELECT 1 FROM jobs WHERE id=? AND owner_id=?', (job_id, owner_id)).fetchone() is not None

    def claim(self, lease_seconds: int = 60, kind: str | None = None) -> dict | None:
        if lease_seconds <= 0:
            raise ValueError('Lease must be positive')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self._reap(db)
            row = db.execute("SELECT * FROM jobs WHERE state='QUEUED' AND available_at<=unixepoch() AND (? IS NULL OR kind=?) "
                             "ORDER BY created, rowid LIMIT 1", (kind, kind)).fetchone()
            if row is None:
                return None
            token = uuid.uuid4().hex
            db.execute("UPDATE jobs SET state='RUNNING', stage='starting', result=NULL, attempt=attempt+1, token=?, lease_until=unixepoch()+?, finished_at=NULL WHERE id=?",
                       (token, lease_seconds, row['id']))
            db.execute('INSERT INTO job_executions (job_id, token) VALUES (?, ?)', (row['id'], token))
            db.execute('INSERT OR REPLACE INTO job_attempts (job_id, attempt, started_at, outcome, stage) '
                       'VALUES (?, ?, unixepoch(), ?, ?)', (row['id'], row['attempt'] + 1, 'RUNNING', 'starting'))
            self._record_stage(db, row['id'], row['attempt'] + 1, 'starting')
            claim = {'id': row['id'], 'kind': row['kind'], 'payload': json.loads(row['payload']),
                     'attempt': row['attempt'] + 1, 'token': token}
            if row['owner_id'] is not None:
                claim['ownerId'] = row['owner_id']
            return claim

    @staticmethod
    def _record_stage(db, job_id: str, attempt: int, stage: str) -> None:
        last = db.execute('SELECT stage FROM job_stage_events WHERE job_id=? AND attempt=? '
                          'ORDER BY id DESC LIMIT 1', (job_id, attempt)).fetchone()
        if last is None or last['stage'] != stage:
            db.execute('INSERT INTO job_stage_events (job_id, attempt, stage, entered_at) '
                       'VALUES (?, ?, ?, unixepoch())', (job_id, attempt, stage))

    @staticmethod
    def _reap(db: sqlite3.Connection) -> int:
        expired = db.execute("SELECT id, attempt FROM jobs WHERE state='RUNNING' AND lease_until<=unixepoch()").fetchall()
        for row in expired:
            outcome = 'FAILED' if row['attempt'] >= 3 else 'QUEUED'
            stage = 'failed' if row['attempt'] >= 3 else 'waiting_retry'
            db.execute("UPDATE job_attempts SET finished_at=unixepoch(), outcome=?, stage=?, code='lease_expired' "
                       'WHERE job_id=? AND attempt=? AND finished_at IS NULL',
                       (outcome, stage, row['id'], row['attempt']))
            LocalJobs._record_stage(db, row['id'], row['attempt'], stage)
        return db.execute("UPDATE jobs SET state=CASE WHEN attempt>=3 THEN 'FAILED' ELSE 'QUEUED' END, "
                          "stage=CASE WHEN attempt>=3 THEN 'failed' ELSE 'waiting_retry' END, "
                          "available_at=unixepoch()+CASE WHEN attempt=1 THEN 10 ELSE 60 END, "
                          "result=?, token=NULL, lease_until=NULL, "
                          "finished_at=CASE WHEN attempt>=3 THEN unixepoch() ELSE NULL END "
                          "WHERE state='RUNNING' AND lease_until<=unixepoch()",
                          (json.dumps({'stage': 'lease_expired'}),)).rowcount

    def reap(self) -> int:
        """Reclaim expired leases independently of task claiming."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            return self._reap(db)

    def renew(self, job_id: str, token: str, lease_seconds: int = 60) -> bool:
        if lease_seconds <= 0:
            raise ValueError('Lease must be positive')
        with self.connect() as db:
            return db.execute("UPDATE jobs SET lease_until=unixepoch()+? WHERE id=? AND token=? "
                              "AND state='RUNNING' AND lease_until>unixepoch()",
                              (lease_seconds, job_id, token)).rowcount == 1

    def set_stage(self, job_id: str, token: str, stage: str) -> bool:
        allowed = {'probe': ('analyze',), 'extract_audio': ('analyze',), 'transcribe': ('analyze',),
                   'select': ('analyze',), 'render': ('preview', 'export'), 'verify': ('preview', 'export')}
        if stage not in allowed:
            raise ValueError('Invalid task stage')
        kinds = allowed[stage]
        with self.connect() as db:
            changed = db.execute("UPDATE jobs SET stage=? WHERE id=? AND token=? AND state='RUNNING' "
                                 "AND lease_until>unixepoch() AND kind IN (?, ?)",
                                 (stage, job_id, token, kinds[0], kinds[-1])).rowcount
            if changed:
                db.execute('UPDATE job_attempts SET stage=? WHERE job_id=? AND finished_at IS NULL', (stage, job_id))
                attempt = db.execute('SELECT attempt FROM jobs WHERE id=?', (job_id,)).fetchone()['attempt']
                self._record_stage(db, job_id, attempt, stage)
            return changed == 1

    def finish(self, job_id: str, token: str, result: dict) -> bool:
        with self.connect() as db:
            changed = db.execute("UPDATE jobs SET state='SUCCEEDED', stage='completed', result=?, token=NULL, lease_until=NULL, "
                                 "finished_at=unixepoch() WHERE id=? AND token=? AND state='RUNNING' AND lease_until>unixepoch()",
                                 (json.dumps(result, ensure_ascii=False), job_id, token)).rowcount
            if changed:
                db.execute("UPDATE job_attempts SET finished_at=unixepoch(), outcome='SUCCEEDED', stage='completed' "
                           'WHERE job_id=? AND finished_at IS NULL', (job_id,))
                attempt = db.execute('SELECT attempt FROM jobs WHERE id=?', (job_id,)).fetchone()['attempt']
                self._record_stage(db, job_id, attempt, 'completed')
            return changed == 1

    def cancel(self, job_id: str, owner_id: str | None = None) -> bool:
        require_owner_or_legacy(owner_id)
        with self.connect() as db:
            changed = db.execute("UPDATE jobs SET state='CANCELLED', stage='cancelled', token=NULL, lease_until=NULL, "
                                 "finished_at=unixepoch() WHERE id=? AND state IN ('QUEUED','RUNNING') AND (? IS NULL OR owner_id=?)", (job_id, owner_id, owner_id)).rowcount
            if changed:
                db.execute("UPDATE job_attempts SET finished_at=unixepoch(), outcome='CANCELLED', stage='cancelled' "
                           'WHERE job_id=? AND finished_at IS NULL', (job_id,))
                attempt = db.execute('SELECT attempt FROM jobs WHERE id=?', (job_id,)).fetchone()['attempt']
                self._record_stage(db, job_id, attempt, 'cancelled')
            return changed == 1

    def acknowledge_stopped(self, job_id: str, token: str) -> bool:
        with self.connect() as db:
            return db.execute("UPDATE job_executions SET stopped_at=unixepoch(), stop_source='worker' "
                              'WHERE job_id=? AND token=? AND stopped_at IS NULL', (job_id, token)).rowcount == 1

    def unconfirmed_executions(self) -> list[dict]:
        """List private execution identifiers for a local operator after a worker crash."""
        with self.connect() as db:
            db.execute('BEGIN')
            return self._unconfirmed_executions_snapshot(db)

    @staticmethod
    def _running_execution_unverifiable(db, job_id=None) -> bool:
        scope = 'j.id=? AND ' if job_id is not None else ''
        return db.execute("SELECT 1 FROM jobs j WHERE " + scope + "j.state='RUNNING' AND ("
                      "NOT EXISTS (SELECT 1 FROM job_executions e WHERE e.job_id=j.id AND e.token=j.token) OR "
                      "(j.lease_until>unixepoch() AND NOT EXISTS (SELECT 1 FROM job_executions e "
                      "WHERE e.job_id=j.id AND e.token=j.token AND e.stopped_at IS NULL))) LIMIT 1",
                          (job_id,) if job_id is not None else ()).fetchone() is not None

    @staticmethod
    def _unconfirmed_executions_snapshot(db) -> list[dict]:
        if db.execute('SELECT 1 FROM job_executions e LEFT JOIN jobs j ON j.id=e.job_id '
                      'WHERE e.stopped_at IS NULL AND j.id IS NULL LIMIT 1').fetchone():
            raise ValueError('JOB_EXECUTIONS_UNVERIFIABLE')
        if LocalJobs._running_execution_unverifiable(db):
            raise ValueError('JOB_EXECUTIONS_UNVERIFIABLE')
        rows = db.execute("SELECT e.job_id, e.token, j.kind, j.state, j.attempt, j.stage, "
                              "CASE WHEN j.state='RUNNING' AND j.token=e.token AND j.lease_until>unixepoch() "
                              "THEN 1 ELSE 0 END AS active_lease "
                              'FROM job_executions e JOIN jobs j ON j.id=e.job_id '
                              'WHERE e.stopped_at IS NULL ORDER BY e.job_id, e.token').fetchall()
        return [{'jobId': row['job_id'], 'token': row['token'], 'kind': row['kind'],
                 'state': row['state'], 'attempt': row['attempt'], 'stage': row['stage'],
                 'activeLease': bool(row['active_lease'])} for row in rows]

    def confirm_execution_stopped(self, job_id: str, token: str) -> bool:
        """Privileged operator confirmation after verifying the worker and descendants exited."""
        if not isinstance(job_id, str) or not re.fullmatch(r'[0-9a-f]{32}', job_id):
            raise ValueError('EXECUTION_NOT_FOUND')
        if not isinstance(token, str) or not token:
            raise ValueError('EXECUTION_NOT_FOUND')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT state, token, lease_until, unixepoch() AS now FROM jobs WHERE id=?',
                             (job_id,)).fetchone()
            execution = db.execute('SELECT stopped_at FROM job_executions WHERE job_id=? AND token=?',
                                   (job_id, token)).fetchone()
            if row is None or execution is None:
                raise ValueError('EXECUTION_NOT_FOUND')
            if execution['stopped_at'] is not None:
                return False
            if (row['state'] == 'RUNNING' and row['token'] == token and row['lease_until']
                    and row['lease_until'] > row['now']):
                raise ValueError('EXECUTION_ACTIVE')
            return db.execute("UPDATE job_executions SET stopped_at=unixepoch(), stop_source='operator' "
                              'WHERE job_id=? AND token=? AND stopped_at IS NULL',
                              (job_id, token)).rowcount == 1

    @staticmethod
    def _require_cleanup_metadata_valid(db):
        # SQLite's json_extract may accept JSON5 values that json_valid rejects.
        # Cleanup must agree with the conservative diagnostics before selecting
        # or mutating any scoped jobs.
        if db.execute("SELECT 1 FROM jobs WHERE "
                      "CASE WHEN json_valid(payload) THEN json_type(payload) ELSE NULL END IS NOT 'object' OR "
                      "(result IS NOT NULL AND CASE WHEN json_valid(result) THEN json_type(result) ELSE NULL END IS NOT 'object') LIMIT 1").fetchone():
            raise ValueError('JOB_METADATA_UNVERIFIABLE')
        # The diagnostic also parses documents in Python; a document accepted by
        # SQLite can exceed Python's nesting limit and cannot be safely scoped.
        for payload, result in db.execute('SELECT payload, result FROM jobs'):
            try:
                json.loads(payload)
                if result is not None:
                    json.loads(result)
            except (TypeError, ValueError, RecursionError):
                raise ValueError('JOB_METADATA_UNVERIFIABLE') from None
        if db.execute('SELECT 1 FROM job_executions e LEFT JOIN jobs j ON j.id=e.job_id '
                      'WHERE e.stopped_at IS NULL AND j.id IS NULL LIMIT 1').fetchone():
            raise ValueError('JOB_EXECUTIONS_UNVERIFIABLE')

    @staticmethod
    def _project_jobs(db, project_id: str):
        LocalJobs._require_cleanup_metadata_valid(db)
        return db.execute("SELECT id, kind, payload, result, owner_id FROM jobs WHERE "
                          "json_extract(payload, '$.projectId')=? OR "
                          "(json_valid(result) AND json_extract(result, '$.projectId')=?) ORDER BY id",
                          (project_id, project_id)).fetchall()

    def has_unconfirmed_cleanup_execution(self, project_id: str, retired_upload_id: str | None = None) -> bool:
        """Report an observed blocker without exposing execution IDs or private job data."""
        with self.connect() as db:
            db.execute('BEGIN')
            rows = self._project_jobs(db, project_id)
            if retired_upload_id is not None:
                rows += self._upload_jobs(db, retired_upload_id)
            return any(db.execute('SELECT 1 FROM job_executions WHERE job_id=? AND stopped_at IS NULL LIMIT 1',
                                  (row['id'],)).fetchone() is not None for row in rows)

    def prepare_project_cleanup(self, project_id: str, expected_owner: str | None) -> tuple[list[dict], bool]:
        """Fence pending work and report whether every execution has stopped."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = self._project_jobs(db, project_id)
            for row in rows:
                payload = json.loads(row['payload'])
                result = json.loads(row['result']) if row['result'] else None
                if (row['owner_id'] != expected_owner or not isinstance(payload, dict)
                        or (result is not None and not isinstance(result, dict))):
                    raise ValueError('Ambiguous project job')
                subjects = [value for value in (payload.get('projectId'), (result or {}).get('projectId')) if value is not None]
                if not subjects or any(value != project_id for value in subjects):
                    raise ValueError('Ambiguous project job')
            for row in rows:
                changed = db.execute("UPDATE jobs SET state='CANCELLED', stage='cancelled', token=NULL, lease_until=NULL, "
                                     "finished_at=COALESCE(finished_at, unixepoch()) WHERE id=? AND state IN ('QUEUED','RUNNING')", (row['id'],)).rowcount
                if changed:
                    attempt = db.execute('SELECT attempt FROM jobs WHERE id=?', (row['id'],)).fetchone()['attempt']
                    self._record_stage(db, row['id'], attempt, 'cancelled')
                db.execute("UPDATE job_attempts SET finished_at=COALESCE(finished_at, unixepoch()), "
                           "outcome='CANCELLED', stage='cancelled' WHERE job_id=? AND finished_at IS NULL", (row['id'],))
            active = any(db.execute('SELECT 1 FROM job_executions WHERE job_id=? AND stopped_at IS NULL LIMIT 1',
                                    (row['id'],)).fetchone() for row in rows)
            return [dict(row) for row in rows], not active

    def mark_project_outputs_for_cleanup(self, project_id: str, expected_ids: list[str], expected_owner: str | None) -> bool:
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = self._project_jobs(db, project_id)
            if [row['id'] for row in rows] != expected_ids:
                return False
            for row in rows:
                if row['owner_id'] != expected_owner:
                    return False
                if db.execute('SELECT 1 FROM job_executions WHERE job_id=? AND stopped_at IS NULL LIMIT 1',
                              (row['id'],)).fetchone():
                    return False
            for row in rows:
                db.execute("UPDATE jobs SET state='CANCELLED', stage='cancelled', token=NULL, lease_until=NULL, "
                           "finished_at=COALESCE(finished_at, unixepoch()) WHERE id=?", (row['id'],))
                attempt = db.execute('SELECT attempt FROM jobs WHERE id=?', (row['id'],)).fetchone()['attempt']
                self._record_stage(db, row['id'], attempt, 'cancelled')
                db.execute("UPDATE job_attempts SET finished_at=COALESCE(finished_at, unixepoch()), "
                           "outcome='CANCELLED', stage='cancelled' WHERE job_id=? AND finished_at IS NULL", (row['id'],))
            return True

    def purge_project_jobs(self, project_id: str, expected_ids: list[str], expected_owner: str | None) -> bool:
        """Remove only the previously verified, quiescent project jobs."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = self._project_jobs(db, project_id)
            if [row['id'] for row in rows] != expected_ids:
                return False
            for row in rows:
                if row['owner_id'] != expected_owner:
                    return False
                if db.execute('SELECT 1 FROM job_executions WHERE job_id=? AND stopped_at IS NULL LIMIT 1',
                              (row['id'],)).fetchone():
                    return False
            for row in rows:
                for table in ('job_retries', 'job_retry_requests'):
                    db.execute(f'DELETE FROM {table} WHERE original_job_id=? OR retry_job_id=?', (row['id'], row['id']))
                for table in ('job_requests', 'job_deduplication', 'job_executions', 'job_attempts', 'job_stage_events'):
                    db.execute(f'DELETE FROM {table} WHERE job_id=?', (row['id'],))
                db.execute('DELETE FROM jobs WHERE id=?', (row['id'],))
            return True

    @staticmethod
    def _upload_jobs(db, upload_id: str):
        LocalJobs._require_cleanup_metadata_valid(db)
        return db.execute("SELECT id, kind, payload, result, owner_id FROM jobs WHERE json_extract(payload, '$.uploadId')=? ORDER BY id",
                          (upload_id,)).fetchall()

    def prepare_upload_cleanup(self, upload_id: str, expected_owner: str | None) -> tuple[list[dict], bool]:
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = self._upload_jobs(db, upload_id)
            for row in rows:
                payload = json.loads(row['payload'])
                if (row['kind'] != 'analyze' or row['owner_id'] != expected_owner
                        or not isinstance(payload, dict) or payload.get('projectId') is not None):
                    raise ValueError('Ambiguous upload job')
            for row in rows:
                changed = db.execute("UPDATE jobs SET state='CANCELLED', stage='cancelled', token=NULL, lease_until=NULL, "
                                     "finished_at=COALESCE(finished_at, unixepoch()) WHERE id=? AND state IN ('QUEUED','RUNNING')", (row['id'],)).rowcount
                if changed:
                    attempt = db.execute('SELECT attempt FROM jobs WHERE id=?', (row['id'],)).fetchone()['attempt']
                    self._record_stage(db, row['id'], attempt, 'cancelled')
                db.execute("UPDATE job_attempts SET finished_at=COALESCE(finished_at, unixepoch()), "
                           "outcome='CANCELLED', stage='cancelled' WHERE job_id=? AND finished_at IS NULL", (row['id'],))
            active = any(db.execute('SELECT 1 FROM job_executions WHERE job_id=? AND stopped_at IS NULL LIMIT 1',
                                    (row['id'],)).fetchone() for row in rows)
            return [dict(row) for row in rows], not active

    def purge_upload_jobs(self, upload_id: str, expected_ids: list[str], expected_owner: str | None) -> bool:
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = self._upload_jobs(db, upload_id)
            if [row['id'] for row in rows] != expected_ids:
                return False
            for row in rows:
                payload = json.loads(row['payload'])
                if (row['kind'] != 'analyze' or row['owner_id'] != expected_owner
                        or not isinstance(payload, dict) or payload.get('projectId') is not None):
                    return False
                if db.execute('SELECT 1 FROM job_executions WHERE job_id=? AND stopped_at IS NULL LIMIT 1',
                              (row['id'],)).fetchone():
                    return False
            for row in rows:
                for table in ('job_retries', 'job_retry_requests'):
                    db.execute(f'DELETE FROM {table} WHERE original_job_id=? OR retry_job_id=?', (row['id'], row['id']))
                for table in ('job_requests', 'job_deduplication', 'job_executions', 'job_attempts', 'job_stage_events'):
                    db.execute(f'DELETE FROM {table} WHERE job_id=?', (row['id'],))
                db.execute('DELETE FROM jobs WHERE id=?', (row['id'],))
            return True

    def fail(self, job_id: str, token: str, stage: str, retryable: bool = False, code: str | None = None) -> bool:
        allowed_code = ((code == 'NO_SPEECH' and stage == 'transcribe')
                        or (code == 'RENDER_VERSION_MISMATCH' and stage == 'render'))
        if code is not None and (not allowed_code or retryable):
            raise ValueError('Invalid failure code')
        result = {'stage': stage}
        if code is not None:
            result['code'] = code
        with self.connect() as db:
            changed = db.execute("UPDATE jobs SET state=CASE WHEN ? AND attempt<3 THEN 'QUEUED' ELSE 'FAILED' END, "
                                 "stage=CASE WHEN ? AND attempt<3 THEN 'waiting_retry' ELSE 'failed' END, "
                                 "available_at=CASE WHEN ? AND attempt<3 THEN unixepoch()+CASE WHEN attempt=1 THEN 10 ELSE 60 END ELSE 0 END, "
                                 "result=?, token=NULL, lease_until=NULL, "
                                 "finished_at=CASE WHEN ? AND attempt<3 THEN NULL ELSE unixepoch() END "
                                 "WHERE id=? AND token=? AND state='RUNNING' AND lease_until>unixepoch()",
                                 (retryable, retryable, retryable, json.dumps(result), retryable, job_id, token)).rowcount
            if changed:
                db.execute("UPDATE job_attempts SET finished_at=unixepoch(), "
                           'outcome=(SELECT state FROM jobs WHERE id=?), stage=(SELECT stage FROM jobs WHERE id=?), code=? '
                           'WHERE job_id=? AND finished_at IS NULL',
                           (job_id, job_id, code, job_id))
                state = db.execute('SELECT attempt, stage FROM jobs WHERE id=?', (job_id,)).fetchone()
                self._record_stage(db, job_id, state['attempt'], state['stage'])
            return changed == 1

    def get(self, job_id: str, owner_id: str | None = None) -> dict | None:
        require_owner_or_legacy(owner_id)
        with self.connect() as db:
            row = db.execute('SELECT id, kind, state, stage, attempt, result, payload, created, finished_at, trace_id, '
                             'unixepoch() AS now FROM jobs WHERE id=? AND (? IS NULL OR owner_id=?)',
                             (job_id, owner_id, owner_id)).fetchone()
            if row is None:
                return None
            attempts = db.execute('SELECT attempt, started_at, finished_at, outcome, stage, code '
                                  'FROM job_attempts WHERE job_id=? ORDER BY attempt', (job_id,)).fetchall()
            stage_events = db.execute('SELECT attempt, stage, entered_at FROM job_stage_events '
                                      'WHERE job_id=? ORDER BY id', (job_id,)).fetchall()
        data = dict(row)
        payload = json.loads(data.pop('payload'))
        data['result'] = json.loads(data['result']) if data['result'] else None
        data['traceId'] = data.pop('trace_id', None)
        created, finished, now = data.pop('created'), data.pop('finished_at'), data.pop('now')
        if finished is None and data['state'] not in ('QUEUED', 'RUNNING'):
            finished = created
        data['createdAt'] = created
        data['finishedAt'] = finished
        data['elapsedSeconds'] = max(0, (finished if finished is not None else now) - created)
        data['attempts'] = [{'attempt': item['attempt'], 'startedAt': item['started_at'],
                             'finishedAt': item['finished_at'], 'outcome': item['outcome'],
                             'stage': item['stage'], 'code': item['code']} for item in attempts]
        data['stageEvents'] = [{'attempt': item['attempt'], 'stage': item['stage'],
                                'enteredAt': item['entered_at']} for item in stage_events]
        if data['kind'] == 'analyze':
            data['context'] = {key: payload.get(key) for key in ('uploadId', 'topic', 'targetSec', 'requiredKeyword')}
        return data

    def access_scope(self, job_id: str, owner_id: str | None = None) -> dict | None:
        """Return private subject identifiers without exposing the stored job payload."""
        require_owner_or_legacy(owner_id)
        with self.connect() as db:
            row = db.execute('SELECT payload, result FROM jobs WHERE id=? AND (? IS NULL OR owner_id=?)', (job_id, owner_id, owner_id)).fetchone()
        if row is None:
            return None
        payload = json.loads(row['payload'])
        result = json.loads(row['result']) if row['result'] else None
        project_ids = set()
        for data in (payload, result):
            if isinstance(data, dict) and data.get('projectId') is not None:
                if not isinstance(data['projectId'], str) or not data['projectId']:
                    raise ValueError('Invalid project scope')
                project_ids.add(data['projectId'])
        upload_id = payload.get('uploadId') if isinstance(payload, dict) else None
        if upload_id is not None and (not isinstance(upload_id, str) or not upload_id):
            raise ValueError('Invalid upload scope')
        return {'projectIds': sorted(project_ids), 'uploadId': upload_id}

    def may_cleanup_artifact(self, job_id: str, token: str, temporary: bool = False) -> bool:
        """Only a known media task can authorize cleanup of an unprotected attempt."""
        with self.connect() as db:
            row = db.execute('SELECT kind, state, token, lease_until, payload, result, unixepoch() AS now FROM jobs WHERE id=?',
                             (job_id,)).fetchone()
            unconfirmed = db.execute('SELECT 1 FROM job_executions WHERE job_id=? AND token=? AND stopped_at IS NULL',
                                     (job_id, token)).fetchone()
        if row is None or row['kind'] not in ('preview', 'export'):
            return False
        if unconfirmed:
            try:
                payload = json.loads(row['payload'])
                result_scope = json.loads(row['result']) if row['result'] else None
            except (TypeError, ValueError):
                return False
            if any(isinstance(value, dict) and value.get('projectId') is not None for value in (payload, result_scope)):
                return False
        if row['state'] == 'RUNNING' and row['token'] == token and row['lease_until'] and row['lease_until'] > row['now']:
            return False
        if row['state'] == 'SUCCEEDED':
            try:
                result = json.loads(row['result'])
            except (TypeError, ValueError):
                return False
            if not isinstance(result, dict) or not isinstance(result.get('artifact'), str):
                return False
            if not re.fullmatch(re.escape(job_id) + r'-[0-9a-f]{32}\.mp4', result['artifact']):
                return False
            if not temporary and result.get('artifact') == f'{job_id}-{token}.mp4':
                return False
        return True

    def may_cleanup_analysis(self, job_id: str, token: str) -> bool:
        """Keep the working directory of a live analysis attempt until its lease ends."""
        with self.connect() as db:
            row = db.execute('SELECT kind, state, token, lease_until, payload, unixepoch() AS now FROM jobs WHERE id=?',
                             (job_id,)).fetchone()
            unconfirmed = db.execute('SELECT 1 FROM job_executions WHERE job_id=? AND token=? AND stopped_at IS NULL',
                                     (job_id, token)).fetchone()
        if row is None or row['kind'] != 'analyze':
            return False
        if unconfirmed:
            try:
                payload = json.loads(row['payload'])
            except (TypeError, ValueError):
                return False
            if isinstance(payload, dict) and payload.get('uploadId') is not None:
                return False
        return not (row['state'] == 'RUNNING' and row['token'] == token and
                    row['lease_until'] and row['lease_until'] > row['now'])

    def latest_revision_jobs(self, project_id: str, intent_id: str, revision: int, owner_id: str | None = None) -> dict:
        """Return the latest preview and export for exactly this saved project revision."""
        require_owner_or_legacy(owner_id)
        with self.connect() as db:
            rows = db.execute("SELECT id, kind FROM jobs WHERE kind IN ('preview', 'export') "
                              "AND json_extract(payload, '$.projectId')=? "
                              "AND json_extract(payload, '$.intentId')=? "
                              "AND json_extract(payload, '$.revision')=? AND (? IS NULL OR owner_id=?) ORDER BY rowid DESC",
                              (project_id, intent_id, revision, owner_id, owner_id)).fetchall()
        result = {}
        for row in rows:
            result.setdefault(row['kind'], row['id'])
        return result
