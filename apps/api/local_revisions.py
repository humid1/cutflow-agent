"""Local-only revision storage prototype with optimistic concurrency control."""
from __future__ import annotations

import json
import hashlib
import sqlite3
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'packages' / 'planner'))
from edit import build_edit
from planner import Sentence
if __package__:
    from .owner_scope import key_hash, require_owner_or_legacy, scoped_key, valid_owner
else:
    from owner_scope import key_hash, require_owner_or_legacy, scoped_key, valid_owner


class Conflict(ValueError):
    pass


PROJECT_TTL_SECONDS = 7 * 24 * 60 * 60
REQUEST_KEY_RETENTION_SECONDS = 30 * 24 * 60 * 60
CLEANUP_ASSOCIATION_RETENTION_SECONDS = 30 * 24 * 60 * 60
CLEANUP_OBSERVATIONS = frozenset({'CONFIGURATION_REQUIRED', 'ARTIFACT_DIRECTORY_UNAVAILABLE',
    'UNCONFIRMED_EXECUTION', 'CONSISTENCY_REVIEW', 'ARTIFACTS_REMAIN',
    'UPLOAD_CLEANUP_PENDING', 'PROJECT_CLEANUP_PENDING', 'CLEANUP_ERROR'})


class LocalRevisions:
    def __init__(self, database: Path):
        self.database = database
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY, intent_id TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
                    transcript TEXT NOT NULL, cues TEXT NOT NULL, duration_ms INTEGER NOT NULL, keyword TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS revisions (
                    project_id TEXT NOT NULL, revision INTEGER NOT NULL, intent_id TEXT NOT NULL,
                    parent INTEGER NOT NULL, document TEXT NOT NULL,
                    PRIMARY KEY (project_id, revision), FOREIGN KEY (project_id) REFERENCES projects(id)
                );
                CREATE TABLE IF NOT EXISTS revision_requests (
                    project_id TEXT NOT NULL, request_key TEXT NOT NULL, request_hash TEXT NOT NULL,
                    revision INTEGER NOT NULL, PRIMARY KEY (project_id, request_key),
                    FOREIGN KEY (project_id, revision) REFERENCES revisions(project_id, revision)
                );
                CREATE TABLE IF NOT EXISTS project_requests (
                    request_key TEXT PRIMARY KEY, request_hash TEXT NOT NULL, project_id TEXT NOT NULL,
                    intent_id TEXT NOT NULL, FOREIGN KEY (project_id) REFERENCES projects(id)
                );
                CREATE TABLE IF NOT EXISTS intent_requests (
                    project_id TEXT NOT NULL, request_key TEXT NOT NULL, request_hash TEXT NOT NULL,
                    intent_id TEXT NOT NULL, PRIMARY KEY (project_id, request_key),
                    FOREIGN KEY (project_id) REFERENCES projects(id)
                );
                CREATE TABLE IF NOT EXISTS retiring_uploads (
                    upload_id TEXT PRIMARY KEY, retired_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS deleted_project_request_keys (
                    key_hash TEXT PRIMARY KEY, deleted_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS project_cleanup_associations (
                    project_id TEXT PRIMARY KEY, has_upload INTEGER NOT NULL CHECK(has_upload IN (0, 1)),
                    upload_id TEXT, recorded_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
                    CHECK((has_upload=0 AND upload_id IS NULL) OR (has_upload=1 AND upload_id IS NOT NULL)),
                    FOREIGN KEY (project_id) REFERENCES projects(id)
                );
                CREATE TABLE IF NOT EXISTS project_cleanup_observations (
                    project_id TEXT PRIMARY KEY, reason TEXT NOT NULL, observed_at INTEGER NOT NULL,
                    FOREIGN KEY (project_id) REFERENCES projects(id)
                );
            ''')
            db.execute('BEGIN IMMEDIATE')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(projects)')}
            if 'topic' not in columns:
                db.execute("ALTER TABLE projects ADD COLUMN topic TEXT NOT NULL DEFAULT ''")
            if 'target_sec' not in columns:
                db.execute('ALTER TABLE projects ADD COLUMN target_sec INTEGER NOT NULL DEFAULT 45')
            if 'upload_id' not in columns:
                db.execute('ALTER TABLE projects ADD COLUMN upload_id TEXT')
            if 'created_at' not in columns:
                db.execute('ALTER TABLE projects ADD COLUMN created_at INTEGER')
            if 'updated_at' not in columns:
                db.execute('ALTER TABLE projects ADD COLUMN updated_at INTEGER')
            if 'lifecycle_state' not in columns:
                db.execute("ALTER TABLE projects ADD COLUMN lifecycle_state TEXT NOT NULL DEFAULT 'ACTIVE'")
            if 'expires_at' not in columns:
                db.execute('ALTER TABLE projects ADD COLUMN expires_at INTEGER')
                # Legacy records with unknown creation dates keep an unknown expiry.
                db.execute('UPDATE projects SET expires_at=created_at+? WHERE created_at IS NOT NULL',
                           (PROJECT_TTL_SECONDS,))
            if 'expiry_enabled' not in columns:
                # Existing prototype projects are not silently enrolled in automatic deletion.
                db.execute('ALTER TABLE projects ADD COLUMN expiry_enabled INTEGER NOT NULL DEFAULT 0')
            if 'deleting_at' not in columns:
                db.execute('ALTER TABLE projects ADD COLUMN deleting_at INTEGER')
            if 'scrubbed_at' not in columns:
                db.execute('ALTER TABLE projects ADD COLUMN scrubbed_at INTEGER')
            if 'owner_id' not in columns:
                db.execute('ALTER TABLE projects ADD COLUMN owner_id TEXT')
            if 'cleaned_at' not in {row['name'] for row in db.execute('PRAGMA table_info(retiring_uploads)')}:
                db.execute('ALTER TABLE retiring_uploads ADD COLUMN cleaned_at INTEGER')
            db.execute('CREATE INDEX IF NOT EXISTS projects_updated_idx ON projects(updated_at DESC)')
            db.execute('CREATE INDEX IF NOT EXISTS projects_lifecycle_idx ON projects(lifecycle_state, expires_at)')
            db.execute('CREATE INDEX IF NOT EXISTS projects_owner_idx ON projects(owner_id, id)')
            db.execute("INSERT OR IGNORE INTO retiring_uploads (upload_id, retired_at) "
                       "SELECT DISTINCT p.upload_id, unixepoch() FROM projects p "
                       "WHERE p.lifecycle_state='DELETING' AND p.upload_id IS NOT NULL "
                       "AND NOT EXISTS (SELECT 1 FROM projects a WHERE a.upload_id=p.upload_id AND a.lifecycle_state='ACTIVE')")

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
    def _live(row) -> bool:
        return bool(row and row['lifecycle_state'] == 'ACTIVE' and
                    (not row['expiry_enabled'] or (row['expires_at'] is not None and row['expires_at'] > row['now'])))

    @staticmethod
    def _upload_unavailable(db, upload_id: str) -> bool:
        if db.execute('SELECT 1 FROM retiring_uploads WHERE upload_id=?', (upload_id,)).fetchone():
            return True
        has_reference = db.execute('SELECT 1 FROM projects WHERE upload_id=? LIMIT 1', (upload_id,)).fetchone()
        live_reference = db.execute("SELECT 1 FROM projects WHERE upload_id=? AND lifecycle_state='ACTIVE' "
                                    'AND (expiry_enabled=0 OR expires_at>unixepoch()) LIMIT 1', (upload_id,)).fetchone()
        return bool(has_reference and not live_reference)

    def create(self, sentences: list[dict], cues: list[dict], duration_ms: int, keyword: str,
               request_key: str | None = None, topic: str = '', target_sec: int = 45,
               upload_id: str | None = None, owner_id: str | None = None) -> dict:
        require_owner_or_legacy(owner_id)
        request_key = scoped_key(request_key, owner_id, 'project-request')
        payload = {'sentences': sentences, 'cues': cues, 'durationMs': duration_ms, 'keyword': keyword}
        if topic or target_sec != 45:
            payload.update({'topic': topic, 'targetSec': target_sec})
        if upload_id is not None:
            payload['uploadId'] = upload_id
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                           separators=(',', ':')).encode('utf-8')).hexdigest()
        project_id, intent_id = uuid.uuid4().hex, uuid.uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if request_key is not None:
                request_hash = key_hash(request_key)
                if db.execute('SELECT 1 FROM deleted_project_request_keys WHERE key_hash=?', (request_hash,)).fetchone():
                    raise Conflict('IDEMPOTENCY_EXPIRED')
                old = db.execute('SELECT * FROM project_requests WHERE request_key=?', (request_key,)).fetchone()
                if old:
                    if old['request_hash'] != digest:
                        raise Conflict('IDEMPOTENCY_CONFLICT')
                    state = db.execute('SELECT lifecycle_state, expiry_enabled, expires_at, owner_id, unixepoch() AS now FROM projects WHERE id=?', (old['project_id'],)).fetchone()
                    if not self._live(state):
                        raise Conflict('PROJECT_UNAVAILABLE')
                    if state['owner_id'] != owner_id:
                        raise Conflict('IDEMPOTENCY_CONFLICT')
                    if upload_id is not None and self._upload_unavailable(db, upload_id):
                        raise Conflict('UPLOAD_UNAVAILABLE')
                    return {'id': old['project_id'], 'intentId': old['intent_id'], 'revision': 0,
                            'expiresAt': state['expires_at'] if state['expiry_enabled'] else None}
            if upload_id is not None and self._upload_unavailable(db, upload_id):
                raise Conflict('UPLOAD_UNAVAILABLE')
            db.execute('INSERT INTO projects (id, intent_id, revision, transcript, cues, duration_ms, keyword, topic, target_sec, upload_id, created_at, updated_at, expires_at, expiry_enabled, owner_id) VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?, unixepoch(), unixepoch(), unixepoch()+?, 1, ?)',
                       (project_id, intent_id, json.dumps(sentences, ensure_ascii=False),
                        json.dumps(cues, ensure_ascii=False), duration_ms, keyword, topic, target_sec, upload_id, PROJECT_TTL_SECONDS, owner_id))
            if request_key is not None:
                db.execute('INSERT INTO project_requests VALUES (?, ?, ?, ?)', (request_key, digest, project_id, intent_id))
            expires_at = db.execute('SELECT expires_at FROM projects WHERE id=?', (project_id,)).fetchone()['expires_at']
        return {'id': project_id, 'intentId': intent_id, 'revision': 0, 'expiresAt': expires_at}

    def owned_by(self, project_id: str, owner_id: str) -> bool:
        if not valid_owner(project_id) or not valid_owner(owner_id):
            return False
        with self.connect() as db:
            return db.execute('SELECT 1 FROM projects WHERE id=? AND owner_id=?', (project_id, owner_id)).fetchone() is not None

    def request_outcome(self, kind: str, request_key: str, project_id: str | None,
                        owner_id: str | None = None) -> dict | None:
        """Read a committed request mapping without exposing the request or its content."""
        require_owner_or_legacy(owner_id)
        if (kind not in ('create', 'save', 'restore', 'intent') or not isinstance(request_key, str)
                or not request_key.strip() or len(request_key) > 128 or '\x00' in request_key):
            raise ValueError('Invalid request')
        if (kind == 'create' and project_id is not None) or (kind != 'create' and not valid_owner(project_id)):
            raise ValueError('Invalid request')
        with self.connect() as db:
            db.execute('BEGIN')
            if kind == 'create':
                key = scoped_key(request_key, owner_id, 'project-request')
                record = db.execute('SELECT project_id FROM project_requests WHERE request_key=?', (key,)).fetchone()
                if record is None:
                    return None
                project_id = record['project_id']
                if not valid_owner(project_id):
                    return None
            project = db.execute('SELECT owner_id, lifecycle_state, expiry_enabled, expires_at, '
                                 'unixepoch() AS now FROM projects WHERE id=?', (project_id,)).fetchone()
            if not self._live(project) or project['owner_id'] != owner_id:
                return None
            result = {'projectId': project_id}
            if kind == 'intent':
                record = db.execute('SELECT intent_id FROM intent_requests WHERE project_id=? AND request_key=?',
                                    (project_id, request_key)).fetchone()
                if record is None or not valid_owner(record['intent_id']):
                    return None
                result['intentId'] = record['intent_id']
            elif kind in ('save', 'restore'):
                record = db.execute('SELECT r.revision, r.document FROM revision_requests q JOIN revisions r '
                                    'ON r.project_id=q.project_id AND r.revision=q.revision '
                                    'WHERE q.project_id=? AND q.request_key=?', (project_id, request_key)).fetchone()
                if record is None or type(record['revision']) is not int or record['revision'] <= 0:
                    return None
                try:
                    document = json.loads(record['document'])
                except (TypeError, ValueError):
                    return None
                if (not isinstance(document, dict) or type(document.get('revision')) is not int
                        or document['revision'] != record['revision']
                        or not valid_owner(document.get('intentId'))
                        or (('restoredFromRevision' in document) != (kind == 'restore'))):
                    return None
                if kind == 'restore' and (type(document['restoredFromRevision']) is not int
                                          or not 0 < document['restoredFromRevision'] < record['revision']):
                    return None
                result['revision'] = record['revision']
            return result

    def change_intent(self, project_id: str, base_intent: str, keyword: str,
                      topic: str | None = None, target_sec: int | None = None,
                      request_key: str | None = None, owner_id: str | None = None) -> str:
        require_owner_or_legacy(owner_id)
        if request_key is not None and (not request_key.strip() or len(request_key) > 128):
            raise ValueError('Invalid request key')
        if topic is not None and (not topic.strip() or len(topic) > 200):
            raise ValueError('Invalid topic')
        if target_sec is not None and target_sec not in (30, 45, 60):
            raise ValueError('Invalid target duration')
        payload = {'baseIntentId': base_intent, 'keyword': keyword, 'topic': topic, 'targetSec': target_sec}
        digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                           separators=(',', ':')).encode('utf-8')).hexdigest()
        intent = uuid.uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            state = db.execute('SELECT owner_id, lifecycle_state, expiry_enabled, expires_at, unixepoch() AS now FROM projects WHERE id=?', (project_id,)).fetchone()
            if owner_id is not None and (state is None or state['owner_id'] != owner_id):
                raise Conflict('PROJECT_NOT_FOUND')
            if state is not None and not self._live(state):
                raise Conflict('PROJECT_UNAVAILABLE')
            if request_key is not None:
                previous = db.execute('SELECT request_hash, intent_id FROM intent_requests WHERE project_id=? AND request_key=?',
                                      (project_id, request_key)).fetchone()
                if previous:
                    if previous['request_hash'] != digest:
                        raise Conflict('IDEMPOTENCY_CONFLICT')
                    return previous['intent_id']
            changed = db.execute('UPDATE projects SET intent_id=?, keyword=?, topic=COALESCE(?,topic), '
                                 "target_sec=COALESCE(?,target_sec), updated_at=unixepoch() WHERE id=? AND intent_id=? AND lifecycle_state='ACTIVE'",
                                 (intent, keyword, topic, target_sec, project_id, base_intent)).rowcount
            if changed != 1:
                raise Conflict('INTENT_CONFLICT')
            if request_key is not None:
                db.execute('INSERT INTO intent_requests VALUES (?, ?, ?, ?)', (project_id, request_key, digest, intent))
        return intent

    def save(self, project_id: str, intent: str, base_revision: int, first: str, last: str,
             overrides: list[dict], layout: str, request_key: str | None = None,
             restored_from: int | None = None, owner_id: str | None = None,
             style: str = 'standard', highlight_words: list[str] | None = None) -> dict:
        require_owner_or_legacy(owner_id)
        if request_key is not None and (not request_key.strip() or len(request_key) > 128):
            raise ValueError('Invalid request key')
        request = {'intent': intent, 'baseRevision': base_revision, 'first': first, 'last': last,
                   'overrides': overrides, 'layout': layout}
        if style != 'standard':
            request['style'] = style
        if highlight_words:
            request['highlightWords'] = highlight_words
        if restored_from is not None:
            request['restoredFromRevision'] = restored_from
        digest = hashlib.sha256(json.dumps(request, ensure_ascii=False, sort_keys=True,
                                           separators=(',', ':')).encode('utf-8')).hexdigest()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            project = db.execute('SELECT *, unixepoch() AS now FROM projects WHERE id=?', (project_id,)).fetchone()
            if owner_id is not None and (project is None or project['owner_id'] != owner_id):
                raise Conflict('PROJECT_NOT_FOUND')
            if project is not None and not self._live(project):
                raise Conflict('PROJECT_UNAVAILABLE')
            if project is None or project['intent_id'] != intent:
                raise Conflict('INTENT_CONFLICT')
            if request_key is not None:
                existing = db.execute('SELECT request_hash, revision FROM revision_requests WHERE project_id=? AND request_key=?',
                                      (project_id, request_key)).fetchone()
                if existing:
                    if existing['request_hash'] != digest:
                        raise Conflict('IDEMPOTENCY_CONFLICT')
                    row = db.execute('SELECT document FROM revisions WHERE project_id=? AND revision=?',
                                     (project_id, existing['revision'])).fetchone()
                    return json.loads(row['document'])
            if project['revision'] != base_revision:
                raise Conflict('REVISION_CONFLICT')
            if restored_from is not None:
                old = db.execute('SELECT intent_id FROM revisions WHERE project_id=? AND revision=?',
                                 (project_id, restored_from)).fetchone()
                if restored_from < 1 or restored_from > base_revision or old is None:
                    raise Conflict('REVISION_NOT_FOUND')
                if old['intent_id'] != intent:
                    raise Conflict('INTENT_CONFLICT')
            sentences = [Sentence(s['id'], s['startMs'], s['endMs'], s['text'])
                         for s in json.loads(project['transcript'])]
            edit = build_edit(sentences, json.loads(project['cues']), project['duration_ms'],
                              first, last, project['keyword'], overrides, layout, style, highlight_words)
            revision = base_revision + 1
            document = {'revision': revision, 'parentRevision': base_revision, 'intentId': intent, 'edit': edit}
            if restored_from is not None:
                document['restoredFromRevision'] = restored_from
            db.execute('INSERT INTO revisions VALUES (?, ?, ?, ?, ?)',
                       (project_id, revision, intent, base_revision, json.dumps(document, ensure_ascii=False)))
            db.execute('UPDATE projects SET revision=?, updated_at=unixepoch() WHERE id=?', (revision, project_id))
            if request_key is not None:
                db.execute('INSERT INTO revision_requests VALUES (?, ?, ?, ?)',
                           (project_id, request_key, digest, revision))
            return document

    def restore(self, project_id: str, intent: str, base_revision: int, target_revision: int,
                request_key: str | None = None, owner_id: str | None = None) -> dict:
        old = self.get(project_id, target_revision, owner_id=owner_id)
        if old is None:
            raise Conflict('REVISION_NOT_FOUND')
        if old['intentId'] != intent:
            raise Conflict('INTENT_CONFLICT')
        edit = old['edit']
        return self.save(project_id, intent, base_revision, edit['source']['firstSentenceId'],
                         edit['source']['lastSentenceId'], edit['captionOverrides'], edit['layout'],
                         request_key=request_key, restored_from=target_revision, owner_id=owner_id,
                         style=edit.get('style', 'standard'), highlight_words=edit.get('highlightWords'))

    def list_revisions(self, project_id: str, limit: int = 20, offset: int = 0, owner_id: str | None = None) -> dict | None:
        require_owner_or_legacy(owner_id)
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError('Invalid pagination')
        with self.connect() as db:
            db.execute('BEGIN')
            project = db.execute("SELECT intent_id, revision FROM projects WHERE id=? AND lifecycle_state='ACTIVE' "
                                 'AND (expiry_enabled=0 OR expires_at>unixepoch()) AND (? IS NULL OR owner_id=?)', (project_id, owner_id, owner_id)).fetchone()
            if project is None:
                return None
            rows = db.execute('SELECT revision, intent_id, document FROM revisions WHERE project_id=? '
                              'ORDER BY revision DESC LIMIT ? OFFSET ?', (project_id, limit + 1, offset)).fetchall()
        history = []
        for row in rows[:limit]:
            document = json.loads(row['document'])
            source = document['edit']['source']
            history.append({'revision': row['revision'], 'inMs': source['inMs'], 'outMs': source['outMs'],
                            'layout': document['edit']['layout'], 'restorable': row['intent_id'] == project['intent_id'],
                            'restoredFromRevision': document.get('restoredFromRevision')})
        return {'currentRevision': project['revision'], 'revisions': history, 'hasMore': len(rows) > limit}

    def list_projects(self, limit: int = 20, offset: int = 0, owner_id: str | None = None) -> dict:
        require_owner_or_legacy(owner_id)
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError('Invalid pagination')
        with self.connect() as db:
            rows = db.execute("SELECT id, topic, revision, target_sec, updated_at, expires_at, expiry_enabled FROM projects WHERE lifecycle_state='ACTIVE' "
                              'AND (expiry_enabled=0 OR expires_at>unixepoch()) '
                              'AND (? IS NULL OR owner_id=?) ORDER BY updated_at DESC, rowid DESC LIMIT ? OFFSET ?',
                              (owner_id, owner_id, limit + 1, offset)).fetchall()
        return {'projects': [{'id': row['id'], 'topic': row['topic'], 'revision': row['revision'],
                              'targetSec': row['target_sec'], 'updatedAt': row['updated_at'],
                              'expiresAt': row['expires_at'] if row['expiry_enabled'] else None}
                             for row in rows[:limit]], 'hasMore': len(rows) > limit}

    def get(self, project_id: str, revision: int, owner_id: str | None = None) -> dict | None:
        require_owner_or_legacy(owner_id)
        with self.connect() as db:
            row = db.execute("SELECT r.document FROM revisions r JOIN projects p ON p.id=r.project_id "
                             "WHERE r.project_id=? AND r.revision=? AND p.lifecycle_state='ACTIVE' "
                             'AND (p.expiry_enabled=0 OR p.expires_at>unixepoch()) AND (? IS NULL OR p.owner_id=?)',
                             (project_id, revision, owner_id, owner_id)).fetchone()
            return json.loads(row['document']) if row else None

    def get_project(self, project_id: str, owner_id: str | None = None) -> dict | None:
        require_owner_or_legacy(owner_id)
        with self.connect() as db:
            db.execute('BEGIN')
            row = db.execute("SELECT * FROM projects WHERE id=? AND lifecycle_state='ACTIVE' "
                             'AND (expiry_enabled=0 OR expires_at>unixepoch()) AND (? IS NULL OR owner_id=?)', (project_id, owner_id, owner_id)).fetchone()
            if row is None:
                return None
            latest = db.execute('SELECT document FROM revisions WHERE project_id=? AND revision=? AND intent_id=?',
                                (project_id, row['revision'], row['intent_id'])).fetchone()
            return {'id': row['id'], 'intentId': row['intent_id'], 'revision': row['revision'],
                    'durationMs': row['duration_ms'], 'requiredKeyword': row['keyword'],
                    'topic': row['topic'], 'targetSec': row['target_sec'],
                    'expiresAt': row['expires_at'] if row['expiry_enabled'] else None,
                    'uploadId': row['upload_id'],
                    'sentences': json.loads(row['transcript']), 'cues': json.loads(row['cues']),
                    'latestRevision': json.loads(latest['document']) if latest else None,
                    'hasCurrentRevision': latest is not None}

    def with_current_revision(self, project_id: str, intent: str, revision: int, callback, owner_id: str | None = None):
        """Hold a write lock while a caller creates a task for the current immutable revision."""
        require_owner_or_legacy(owner_id)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            project = db.execute('SELECT owner_id, intent_id, revision, upload_id, lifecycle_state, expiry_enabled, expires_at, unixepoch() AS now FROM projects WHERE id=?', (project_id,)).fetchone()
            if owner_id is not None and (project is None or project['owner_id'] != owner_id):
                raise Conflict('PROJECT_NOT_FOUND')
            if project is not None and not self._live(project):
                raise Conflict('PROJECT_UNAVAILABLE')
            if project is None or project['intent_id'] != intent:
                raise Conflict('INTENT_CONFLICT')
            if project['revision'] != revision or revision <= 0:
                raise Conflict('REVISION_CONFLICT')
            if not project['upload_id']:
                raise Conflict('UPLOAD_REQUIRED')
            saved = db.execute('SELECT document, intent_id FROM revisions WHERE project_id=? AND revision=?',
                               (project_id, revision)).fetchone()
            if saved is None or saved['intent_id'] != intent:
                raise Conflict('INTENT_CONFLICT')
            return callback(project['upload_id'], json.loads(saved['document']))

    def begin_deletion(self, project_id: str, only_if_expired: bool = False, owner_id: str | None = None) -> bool:
        """Durably fence project writes before a later cleanup coordinator removes data."""
        require_owner_or_legacy(owner_id)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT owner_id, lifecycle_state, expiry_enabled, expires_at, unixepoch() AS now FROM projects WHERE id=?',
                             (project_id,)).fetchone()
            if row is None or (owner_id is not None and row['owner_id'] != owner_id):
                return False
            if row['lifecycle_state'] == 'DELETING':
                return True
            if row['lifecycle_state'] != 'ACTIVE':
                return False
            if only_if_expired and (not row['expiry_enabled'] or row['expires_at'] is None or row['expires_at'] > row['now']):
                return False
            db.execute("UPDATE projects SET lifecycle_state='DELETING', deleting_at=unixepoch() WHERE id=?", (project_id,))
            db.execute("INSERT OR IGNORE INTO retiring_uploads (upload_id, retired_at) "
                       "SELECT p.upload_id, unixepoch() FROM projects p WHERE p.id=? AND p.upload_id IS NOT NULL "
                       "AND NOT EXISTS (SELECT 1 FROM projects a WHERE a.upload_id=p.upload_id AND a.lifecycle_state='ACTIVE')",
                       (project_id,))
            return True

    def project_active(self, project_id: str, owner_id: str | None = None) -> bool:
        require_owner_or_legacy(owner_id)
        with self.connect() as db:
            return db.execute("SELECT 1 FROM projects WHERE id=? AND lifecycle_state='ACTIVE' "
                              'AND (expiry_enabled=0 OR expires_at>unixepoch()) AND (? IS NULL OR owner_id=?)', (project_id, owner_id, owner_id)).fetchone() is not None

    def project_deleting(self, project_id: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM projects WHERE id=? AND lifecycle_state='DELETING'", (project_id,)).fetchone() is not None

    def deleting_project_owner(self, project_id: str) -> tuple[bool, str | None]:
        with self.connect() as db:
            row = db.execute("SELECT owner_id FROM projects WHERE id=? AND lifecycle_state='DELETING'", (project_id,)).fetchone()
            return (row is not None, row['owner_id'] if row is not None else None)

    def project_needs_scrub(self, project_id: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM projects WHERE id=? AND lifecycle_state='DELETING' AND scrubbed_at IS NULL",
                              (project_id,)).fetchone() is not None

    def record_cleanup_observation(self, project_id: str, reason: str) -> bool:
        """Keep only a sanitized last observation while the project remains pending."""
        if reason not in CLEANUP_OBSERVATIONS:
            raise ValueError('Invalid cleanup observation')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            return db.execute("INSERT INTO project_cleanup_observations (project_id, reason, observed_at) "
                              "SELECT id, ?, unixepoch() FROM projects WHERE id=? AND lifecycle_state='DELETING' AND scrubbed_at IS NULL "
                              "ON CONFLICT(project_id) DO UPDATE SET reason=excluded.reason, observed_at=excluded.observed_at",
                              (reason, project_id)).rowcount == 1

    def upload_retiring(self, upload_id: str) -> bool:
        with self.connect() as db:
            return self._upload_unavailable(db, upload_id)

    def retired_upload_status(self, upload_id: str) -> str | None:
        with self.connect() as db:
            row = db.execute('SELECT cleaned_at FROM retiring_uploads WHERE upload_id=?', (upload_id,)).fetchone()
            if row is None:
                return None
            if db.execute("SELECT 1 FROM projects WHERE upload_id=? AND lifecycle_state='ACTIVE'", (upload_id,)).fetchone():
                return 'CONFLICT'
            return 'CLEANED' if row['cleaned_at'] is not None else 'PENDING'

    def retired_upload_owner(self, upload_id: str) -> tuple[bool, str | None]:
        """Require one consistent project owner before retiring a shared source."""
        with self.connect() as db:
            rows = db.execute('SELECT DISTINCT owner_id FROM projects WHERE upload_id=?', (upload_id,)).fetchall()
            if len(rows) != 1:
                return False, None
            return True, rows[0]['owner_id']

    def mark_retired_upload_cleaned(self, upload_id: str) -> bool:
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM projects WHERE upload_id=? AND lifecycle_state='ACTIVE'", (upload_id,)).fetchone():
                return False
            return db.execute('UPDATE retiring_uploads SET cleaned_at=COALESCE(cleaned_at,unixepoch()) WHERE upload_id=?',
                              (upload_id,)).rowcount == 1

    def scrub_project_data(self, project_id: str) -> bool:
        """Scrub known project data but keep deletion pending until all residuals are verified."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            project = db.execute('SELECT lifecycle_state, upload_id, scrubbed_at FROM projects WHERE id=?', (project_id,)).fetchone()
            if project is None:
                return False
            if project['lifecycle_state'] == 'DELETING' and project['scrubbed_at'] is not None:
                return True
            if project['lifecycle_state'] != 'DELETING':
                return False
            upload_id = project['upload_id']
            if upload_id is not None:
                retired = db.execute('SELECT cleaned_at FROM retiring_uploads WHERE upload_id=?', (upload_id,)).fetchone()
                if retired is not None and retired['cleaned_at'] is None:
                    return False
                if retired is None and not db.execute("SELECT 1 FROM projects WHERE upload_id=? AND lifecycle_state='ACTIVE'",
                                                      (upload_id,)).fetchone():
                    return False
            # Capture only the identifier needed for later local verification.
            # The insert and removal of the live reference commit atomically.
            db.execute('INSERT INTO project_cleanup_associations '
                       '(project_id, has_upload, upload_id, recorded_at, expires_at) '
                       'VALUES (?, ?, ?, unixepoch(), unixepoch()+?)',
                       (project_id, int(upload_id is not None), upload_id, CLEANUP_ASSOCIATION_RETENTION_SECONDS))
            for row in db.execute('SELECT request_key FROM project_requests WHERE project_id=?', (project_id,)).fetchall():
                request_hash = key_hash(row['request_key'])
                db.execute('INSERT OR IGNORE INTO deleted_project_request_keys (key_hash, deleted_at) VALUES (?, unixepoch())',
                           (request_hash,))
            for table in ('revision_requests', 'intent_requests', 'revisions', 'project_requests'):
                db.execute(f'DELETE FROM {table} WHERE project_id=?', (project_id,))
            db.execute("UPDATE projects SET scrubbed_at=unixepoch(), intent_id='', revision=0, "
                       "transcript='[]', cues='[]', duration_ms=0, keyword='', topic='', target_sec=45, "
                       "upload_id=NULL, created_at=NULL, updated_at=NULL, expires_at=NULL WHERE id=?", (project_id,))
            try:
                db.execute('DELETE FROM project_cleanup_observations WHERE project_id=?', (project_id,))
            except sqlite3.OperationalError:
                # Diagnostics are advisory; a missing or incompatible table must not block scrubbing.
                pass
            return True

    def prune_cleanup_associations(self) -> int:
        """Forget expired local verification associations; never renew on read."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            return db.execute('DELETE FROM project_cleanup_associations WHERE expires_at <= unixepoch()').rowcount

    def prune_deleted_request_keys(self, retention_seconds: int = REQUEST_KEY_RETENTION_SECONDS) -> int:
        """Forget replay tombstones after the documented retention period."""
        if type(retention_seconds) is not int or retention_seconds <= 0:
            raise ValueError('Invalid retention period')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            return db.execute('DELETE FROM deleted_project_request_keys WHERE deleted_at <= unixepoch()-?',
                              (retention_seconds,)).rowcount

    def with_available_upload(self, upload_id: str, callback):
        """Serialize new upload references with the last project's retirement."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if self._upload_unavailable(db, upload_id):
                raise Conflict('UPLOAD_UNAVAILABLE')
            return callback()

    def pending_deletions(self, limit: int = 100, offset: int = 0) -> list[dict]:
        if not 1 <= limit <= 1000 or offset < 0:
            raise ValueError('Invalid limit')
        with self.connect() as db:
            rows = db.execute("SELECT id, upload_id, deleting_at FROM projects WHERE lifecycle_state='DELETING' AND scrubbed_at IS NULL "
                              'ORDER BY deleting_at, rowid LIMIT ? OFFSET ?', (limit, offset)).fetchall()
        return [{'id': row['id'], 'uploadId': row['upload_id'], 'deletingAt': row['deleting_at']} for row in rows]

    def pending_deletions_batch(self, after_id: str = '', limit: int = 100) -> list[dict]:
        """Scan pending projects by stable ID; concurrent removals cannot shift the cursor."""
        if not isinstance(after_id, str) or len(after_id) > 128 or not 1 <= limit <= 1000:
            raise ValueError('Invalid cleanup cursor')
        with self.connect() as db:
            rows = db.execute("SELECT id, upload_id, deleting_at FROM projects "
                              "WHERE lifecycle_state='DELETING' AND scrubbed_at IS NULL AND id>? "
                              'ORDER BY id LIMIT ?', (after_id, limit)).fetchall()
        return [{'id': row['id'], 'uploadId': row['upload_id'], 'deletingAt': row['deleting_at']} for row in rows]

    def expired_project_ids(self, limit: int = 100) -> list[str]:
        if not 1 <= limit <= 1000:
            raise ValueError('Invalid limit')
        with self.connect() as db:
            rows = db.execute("SELECT id FROM projects WHERE lifecycle_state='ACTIVE' AND expiry_enabled=1 AND expires_at<=unixepoch() "
                              'ORDER BY expires_at, rowid LIMIT ?', (limit,)).fetchall()
        return [row['id'] for row in rows]

    def expire_due(self) -> int:
        """Atomically fence due projects and retire uploads with no remaining live reference."""
        with self.connect() as db:
            due = db.execute("SELECT 1 FROM projects WHERE lifecycle_state='ACTIVE' AND expiry_enabled=1 "
                             'AND expires_at<=unixepoch() LIMIT 1').fetchone()
            if not due:
                return 0
            db.execute('BEGIN IMMEDIATE')
            changed = db.execute("UPDATE projects SET lifecycle_state='DELETING', deleting_at=unixepoch() "
                                 "WHERE lifecycle_state='ACTIVE' AND expiry_enabled=1 AND expires_at<=unixepoch()").rowcount
            db.execute("INSERT OR IGNORE INTO retiring_uploads (upload_id, retired_at) "
                       "SELECT DISTINCT p.upload_id, unixepoch() FROM projects p "
                       "WHERE p.lifecycle_state='DELETING' AND p.upload_id IS NOT NULL "
                       "AND NOT EXISTS (SELECT 1 FROM projects a WHERE a.upload_id=p.upload_id AND a.lifecycle_state='ACTIVE')")
            return changed

    def pending_deletion_upload(self, project_id: str, owner_id: str | None = None) -> str | None:
        """Return the private upload reference only for an owned pending deletion."""
        require_owner_or_legacy(owner_id)
        with self.connect() as db:
            row = db.execute("SELECT upload_id FROM projects WHERE id=? AND lifecycle_state='DELETING' "
                             'AND scrubbed_at IS NULL AND (? IS NULL OR owner_id=?)',
                             (project_id, owner_id, owner_id)).fetchone()
            return row['upload_id'] if row else None

    def deletion_receipts(self, limit: int = 20, owner_id: str | None = None) -> dict:
        require_owner_or_legacy(owner_id)
        if not 1 <= limit <= 100:
            raise ValueError('Invalid limit')
        with self.connect() as db:
            rows = db.execute("SELECT id, deleting_at, scrubbed_at FROM projects WHERE lifecycle_state='DELETING' "
                              'AND (? IS NULL OR owner_id=?) ORDER BY deleting_at DESC, rowid DESC LIMIT ?', (owner_id, owner_id, limit + 1,)).fetchall()
            try:
                ids = [row['id'] for row in rows[:limit]]
                marks = ','.join('?' for _ in ids)
                observations = ({row['project_id']: row for row in db.execute(
                    f'SELECT project_id, reason, observed_at FROM project_cleanup_observations WHERE project_id IN ({marks})',
                    ids).fetchall()} if ids else {})
            except sqlite3.Error:
                observations = {}
        return {'deletions': [{'id': row['id'], 'startedAt': row['deleting_at'],
                               'state': 'RESIDUAL_REVIEW' if row['scrubbed_at'] is not None else 'CLEANING',
                               **({'lastAttempt': {'reason': observations[row['id']]['reason'], 'observedAt': observations[row['id']]['observed_at']}}
                                  if row['scrubbed_at'] is None and row['id'] in observations
                                  and observations[row['id']]['reason'] in CLEANUP_OBSERVATIONS
                                  and type(observations[row['id']]['observed_at']) is int
                                  and observations[row['id']]['observed_at'] > 0 else {})}
                              for row in rows[:limit]], 'hasMore': len(rows) > limit}
