"""Local-only revision storage prototype with optimistic concurrency control."""
from __future__ import annotations

import json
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
            ''')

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

    def create(self, sentences: list[dict], cues: list[dict], duration_ms: int, keyword: str) -> dict:
        project_id, intent_id = uuid.uuid4().hex, uuid.uuid4().hex
        with self.connect() as db:
            db.execute('INSERT INTO projects VALUES (?, ?, 0, ?, ?, ?, ?)',
                       (project_id, intent_id, json.dumps(sentences, ensure_ascii=False),
                        json.dumps(cues, ensure_ascii=False), duration_ms, keyword))
        return {'id': project_id, 'intentId': intent_id, 'revision': 0}

    def change_intent(self, project_id: str, base_intent: str, keyword: str) -> str:
        intent = uuid.uuid4().hex
        with self.connect() as db:
            changed = db.execute('UPDATE projects SET intent_id=?, keyword=? WHERE id=? AND intent_id=?',
                                 (intent, keyword, project_id, base_intent)).rowcount
            if changed != 1:
                raise Conflict('INTENT_CONFLICT')
        return intent

    def save(self, project_id: str, intent: str, base_revision: int, first: str, last: str,
             overrides: list[dict], layout: str) -> dict:
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            project = db.execute('SELECT * FROM projects WHERE id=?', (project_id,)).fetchone()
            if project is None or project['intent_id'] != intent:
                raise Conflict('INTENT_CONFLICT')
            if project['revision'] != base_revision:
                raise Conflict('REVISION_CONFLICT')
            sentences = [Sentence(s['id'], s['startMs'], s['endMs'], s['text'])
                         for s in json.loads(project['transcript'])]
            edit = build_edit(sentences, json.loads(project['cues']), project['duration_ms'],
                              first, last, project['keyword'], overrides, layout)
            revision = base_revision + 1
            document = {'revision': revision, 'parentRevision': base_revision, 'intentId': intent, 'edit': edit}
            db.execute('INSERT INTO revisions VALUES (?, ?, ?, ?, ?)',
                       (project_id, revision, intent, base_revision, json.dumps(document, ensure_ascii=False)))
            db.execute('UPDATE projects SET revision=? WHERE id=?', (revision, project_id))
            return document

    def get(self, project_id: str, revision: int) -> dict | None:
        with self.connect() as db:
            row = db.execute('SELECT document FROM revisions WHERE project_id=? AND revision=?',
                             (project_id, revision)).fetchone()
            return json.loads(row['document']) if row else None
