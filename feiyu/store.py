from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from .config import Settings


class Store:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY,
                    session_key TEXT NOT NULL,
                    question TEXT NOT NULL,
                    reply TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS turns_by_session ON turns (session_key, id);
                CREATE TABLE IF NOT EXISTS activity (
                    id INTEGER PRIMARY KEY,
                    at TEXT NOT NULL,
                    source TEXT NOT NULL,
                    level TEXT NOT NULL,
                    detail TEXT NOT NULL
                );
            """)

    def load_settings(self) -> Settings:
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE id = 1").fetchone()
        return Settings.model_validate_json(row["value"]) if row else Settings()

    def save_settings(self, settings: Settings):
        with self.connect() as db:
            db.execute(
                """INSERT INTO settings VALUES (1, ?)
                   ON CONFLICT (id) DO UPDATE SET value = excluded.value""",
                (settings.model_dump_json(),),
            )

    def history(self, session_key: str, limit: int) -> list[dict[str, str]]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT question, reply FROM turns WHERE session_key = ?
                   ORDER BY id DESC LIMIT ?""",
                (session_key, limit),
            ).fetchall()
        messages = []
        for row in reversed(rows):
            messages.extend((
                {"role": "user", "content": row["question"]},
                {"role": "assistant", "content": row["reply"]},
            ))
        return messages

    def remember(self, session_key: str, question: str, reply: str, limit: int):
        with self.connect() as db:
            db.execute(
                "INSERT INTO turns (session_key, question, reply) VALUES (?, ?, ?)",
                (session_key, question, reply),
            )
            db.execute(
                """DELETE FROM turns WHERE session_key = ? AND id IN (
                       SELECT id FROM turns WHERE session_key = ?
                       ORDER BY id DESC LIMIT -1 OFFSET ?
                   )""",
                (session_key, session_key, limit),
            )

    def reset(self, session_key: str):
        with self.connect() as db:
            db.execute("DELETE FROM turns WHERE session_key = ?", (session_key,))

    def log(self, source: str, level: str, detail: str):
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.connect() as db:
            db.execute(
                "INSERT INTO activity (at, source, level, detail) VALUES (?, ?, ?, ?)",
                (at, source, level, detail),
            )
            db.execute(
                """DELETE FROM activity WHERE id <
                   (SELECT id FROM activity ORDER BY id DESC LIMIT 1 OFFSET 299)"""
            )

    def activity(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM activity ORDER BY id DESC LIMIT 40").fetchall()
        return [dict(row) for row in rows]
