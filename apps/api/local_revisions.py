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


class Conflict(ValueError):
    pass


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
            db.execute('CREATE INDEX IF NOT EXISTS projects_updated_idx ON projects(updated_at DESC)')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, sentences: list[dict], cues: list[dict], duration_ms: int, keyword: str,
               request_key: str | None = None, topic: str = '', target_sec: int = 45,
               upload_id: str | None = None) -> dict:
        if request_key is not None and (not request_key.strip() or len(request_key) > 128):
            raise ValueError('Invalid request key')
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
                old = db.execute('SELECT * FROM project_requests WHERE request_key=?', (request_key,)).fetchone()
                if old:
                    if old['request_hash'] != digest:
                        raise Conflict('IDEMPOTENCY_CONFLICT')
                    return {'id': old['project_id'], 'intentId': old['intent_id'], 'revision': 0}
            db.execute('INSERT INTO projects (id, intent_id, revision, transcript, cues, duration_ms, keyword, topic, target_sec, upload_id, created_at, updated_at) VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?, unixepoch(), unixepoch())',
                       (project_id, intent_id, json.dumps(sentences, ensure_ascii=False),
                        json.dumps(cues, ensure_ascii=False), duration_ms, keyword, topic, target_sec, upload_id))
            if request_key is not None:
                db.execute('INSERT INTO project_requests VALUES (?, ?, ?, ?)', (request_key, digest, project_id, intent_id))
        return {'id': project_id, 'intentId': intent_id, 'revision': 0}

    def change_intent(self, project_id: str, base_intent: str, keyword: str,
                      topic: str | None = None, target_sec: int | None = None,
                      request_key: str | None = None) -> str:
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
            if request_key is not None:
                previous = db.execute('SELECT request_hash, intent_id FROM intent_requests WHERE project_id=? AND request_key=?',
                                      (project_id, request_key)).fetchone()
                if previous:
                    if previous['request_hash'] != digest:
                        raise Conflict('IDEMPOTENCY_CONFLICT')
                    return previous['intent_id']
            changed = db.execute('UPDATE projects SET intent_id=?, keyword=?, topic=COALESCE(?,topic), '
                                 'target_sec=COALESCE(?,target_sec), updated_at=unixepoch() WHERE id=? AND intent_id=?',
                                 (intent, keyword, topic, target_sec, project_id, base_intent)).rowcount
            if changed != 1:
                raise Conflict('INTENT_CONFLICT')
            if request_key is not None:
                db.execute('INSERT INTO intent_requests VALUES (?, ?, ?, ?)', (project_id, request_key, digest, intent))
        return intent

    def save(self, project_id: str, intent: str, base_revision: int, first: str, last: str,
             overrides: list[dict], layout: str, request_key: str | None = None,
             restored_from: int | None = None) -> dict:
        if request_key is not None and (not request_key.strip() or len(request_key) > 128):
            raise ValueError('Invalid request key')
        request = {'intent': intent, 'baseRevision': base_revision, 'first': first, 'last': last,
                   'overrides': overrides, 'layout': layout}
        if restored_from is not None:
            request['restoredFromRevision'] = restored_from
        digest = hashlib.sha256(json.dumps(request, ensure_ascii=False, sort_keys=True,
                                           separators=(',', ':')).encode('utf-8')).hexdigest()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            project = db.execute('SELECT * FROM projects WHERE id=?', (project_id,)).fetchone()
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
                              first, last, project['keyword'], overrides, layout)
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
                request_key: str | None = None) -> dict:
        old = self.get(project_id, target_revision)
        if old is None:
            raise Conflict('REVISION_NOT_FOUND')
        if old['intentId'] != intent:
            raise Conflict('INTENT_CONFLICT')
        edit = old['edit']
        return self.save(project_id, intent, base_revision, edit['source']['firstSentenceId'],
                         edit['source']['lastSentenceId'], edit['captionOverrides'], edit['layout'],
                         request_key=request_key, restored_from=target_revision)

    def list_revisions(self, project_id: str, limit: int = 20, offset: int = 0) -> dict | None:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError('Invalid pagination')
        with self.connect() as db:
            db.execute('BEGIN')
            project = db.execute('SELECT intent_id, revision FROM projects WHERE id=?', (project_id,)).fetchone()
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

    def list_projects(self, limit: int = 20, offset: int = 0) -> dict:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError('Invalid pagination')
        with self.connect() as db:
            rows = db.execute('SELECT id, topic, revision, target_sec, updated_at FROM projects '
                              'ORDER BY updated_at DESC, rowid DESC LIMIT ? OFFSET ?',
                              (limit + 1, offset)).fetchall()
        return {'projects': [{'id': row['id'], 'topic': row['topic'], 'revision': row['revision'],
                              'targetSec': row['target_sec'], 'updatedAt': row['updated_at']}
                             for row in rows[:limit]], 'hasMore': len(rows) > limit}

    def get(self, project_id: str, revision: int) -> dict | None:
        with self.connect() as db:
            row = db.execute('SELECT document FROM revisions WHERE project_id=? AND revision=?',
                             (project_id, revision)).fetchone()
            return json.loads(row['document']) if row else None

    def get_project(self, project_id: str) -> dict | None:
        with self.connect() as db:
            db.execute('BEGIN')
            row = db.execute('SELECT * FROM projects WHERE id=?', (project_id,)).fetchone()
            if row is None:
                return None
            latest = db.execute('SELECT document FROM revisions WHERE project_id=? AND revision=? AND intent_id=?',
                                (project_id, row['revision'], row['intent_id'])).fetchone()
            return {'id': row['id'], 'intentId': row['intent_id'], 'revision': row['revision'],
                    'durationMs': row['duration_ms'], 'requiredKeyword': row['keyword'],
                    'topic': row['topic'], 'targetSec': row['target_sec'],
                    'uploadId': row['upload_id'],
                    'sentences': json.loads(row['transcript']), 'cues': json.loads(row['cues']),
                    'latestRevision': json.loads(latest['document']) if latest else None,
                    'hasCurrentRevision': latest is not None}

    def with_current_revision(self, project_id: str, intent: str, revision: int, callback):
        """Hold a write lock while a caller creates a task for the current immutable revision."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            project = db.execute('SELECT intent_id, revision, upload_id FROM projects WHERE id=?', (project_id,)).fetchone()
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
