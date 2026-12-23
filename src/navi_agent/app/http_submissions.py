from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from navi_agent.events import RuntimeEvent
from navi_agent.runtime import RuntimeResult


class SubmissionStore:
    """Persist HTTP submission state independently of runtime run identity."""

    def __init__(self, path: Path) -> None:
        self._path = path
        with closing(self.connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS http_submissions (
                    submission_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    run_id TEXT,
                    runtime_status TEXT,
                    final_response TEXT
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS http_submission_events (
                    id INTEGER PRIMARY KEY,
                    submission_id TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS http_submission_event_cursor
                ON http_submission_events (submission_id, id)
            """)
            db.execute("""
                UPDATE http_submissions SET status = 'interrupted'
                WHERE status IN ('accepted', 'running')
            """)

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._path)
        db.row_factory = sqlite3.Row
        return db

    def create(self, submission_id: str, session_id: str) -> None:
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT INTO http_submissions (submission_id, session_id, status) VALUES (?, ?, 'accepted')",
                (submission_id, session_id),
            )

    def get(self, submission_id: str) -> dict | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM http_submissions WHERE submission_id = ?", (submission_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def update(
        self, submission_id: str, status: str, result: RuntimeResult | None = None
    ) -> None:
        with closing(self.connect()) as db, db:
            db.execute(
                """UPDATE http_submissions
                SET status = ?, run_id = ?, runtime_status = ?, final_response = ?
                WHERE submission_id = ?""",
                (
                    status,
                    result.run_id or None if result else None,
                    result.status if result else None,
                    result.final_response if result else None,
                    submission_id,
                ),
            )

    def record_event(self, submission_id: str, event: RuntimeEvent) -> None:
        if event.kind == "delta":
            return
        payload = json.dumps({
            "run_id": event.run_id,
            "kind": event.kind,
            "name": event.name,
            "timestamp": event.timestamp,
            "item_id": event.item_id,
        })
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT INTO http_submission_events (submission_id, payload) VALUES (?, ?)",
                (submission_id, payload),
            )

    def events_after(self, submission_id: str, cursor: int) -> list[sqlite3.Row]:
        with closing(self.connect()) as db:
            return db.execute(
                """SELECT id, payload FROM http_submission_events
                WHERE submission_id = ? AND id > ? ORDER BY id LIMIT 100""",
                (submission_id, cursor),
            ).fetchall()
