from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from .config import Settings


class Store:
    def __init__(self, path: Path, notify=None):
        self.path = path
        self._notify = notify

    def _changed(self, kind: str):
        if self._notify is None:
            return
        try:
            self._notify(kind)
        except Exception:
            pass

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
                    reply TEXT NOT NULL,
                    at TEXT
                );
                CREATE INDEX IF NOT EXISTS turns_by_session ON turns (session_key, id);
                CREATE TABLE IF NOT EXISTS activity (
                    id INTEGER PRIMARY KEY,
                    at TEXT NOT NULL,
                    source TEXT NOT NULL,
                    level TEXT NOT NULL,
                    detail TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS persona (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    mood INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mood_log (
                    id INTEGER PRIMARY KEY,
                    at TEXT NOT NULL,
                    mood INTEGER NOT NULL,
                    delta INTEGER NOT NULL,
                    reason TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS mood_log_by_at ON mood_log (at);
                CREATE TABLE IF NOT EXISTS group_messages (
                    id INTEGER PRIMARY KEY,
                    group_id TEXT NOT NULL,
                    at TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    text TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'chat'
                );
                CREATE INDEX IF NOT EXISTS group_messages_by_group ON group_messages (group_id, id);
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(turns)")}
            if "at" not in columns:
                db.execute("ALTER TABLE turns ADD COLUMN at TEXT")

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
        self._changed("settings")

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
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.connect() as db:
            db.execute(
                "INSERT INTO turns (session_key, question, reply, at) VALUES (?, ?, ?, ?)",
                (session_key, question, reply, at),
            )
            db.execute(
                """DELETE FROM turns WHERE session_key = ? AND id IN (
                       SELECT id FROM turns WHERE session_key = ?
                       ORDER BY id DESC LIMIT -1 OFFSET ?
                   )""",
                (session_key, session_key, limit),
            )
        self._changed("memory")

    def recent_turns(self, session_key: str, limit: int) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT question, reply, at FROM turns WHERE session_key = ?
                   ORDER BY id DESC LIMIT ?""",
                (session_key, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def memory_stats(self) -> dict:
        with self.connect() as db:
            row = db.execute(
                "SELECT COUNT(*) AS turns, COUNT(DISTINCT session_key) AS sessions FROM turns"
            ).fetchone()
        return {"turns": row["turns"], "sessions": row["sessions"]}

    def turns_since(self, since: str) -> int:
        with self.connect() as db:
            row = db.execute("SELECT COUNT(*) AS total FROM turns WHERE at >= ?", (since,)).fetchone()
        return row["total"]

    def last_turn_at(self) -> str | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT at FROM turns WHERE at IS NOT NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return row["at"] if row else None

    def sessions_summary(self, limit: int = 50) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT session_key, COUNT(*) AS turns, MAX(at) AS last_at
                   FROM turns GROUP BY session_key
                   ORDER BY COALESCE(MAX(at), '') DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def persona_state(self) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT mood, updated_at FROM persona WHERE id = 1").fetchone()
        return dict(row) if row else None

    def save_persona(self, mood: int, updated_at: str):
        with self.connect() as db:
            db.execute(
                """INSERT INTO persona (id, mood, updated_at) VALUES (1, ?, ?)
                   ON CONFLICT (id) DO UPDATE SET mood = excluded.mood,
                                                  updated_at = excluded.updated_at""",
                (mood, updated_at),
            )
        self._changed("persona")

    def log_mood(self, mood: int, delta: int, reason: str, at: str):
        with self.connect() as db:
            db.execute(
                "INSERT INTO mood_log (at, mood, delta, reason) VALUES (?, ?, ?, ?)",
                (at, mood, delta, reason),
            )
            db.execute(
                """DELETE FROM mood_log WHERE id <
                   (SELECT id FROM mood_log ORDER BY id DESC LIMIT 1 OFFSET 199)"""
            )
        self._changed("mood")

    def mood_history(self, since: str) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT at, mood, delta, reason FROM mood_log
                   WHERE at >= ? ORDER BY id""",
                (since,),
            ).fetchall()
        return [dict(row) for row in rows]

    def reset(self, session_key: str) -> int:
        with self.connect() as db:
            removed = db.execute("DELETE FROM turns WHERE session_key = ?", (session_key,)).rowcount
        self._changed("memory")
        return removed

    # --- Ambient group chat log (kept out of turns so it never counts as a conversation turn) ---

    GROUP_HISTORY_LIMIT = 400

    def add_group_message(self, group_id: str, user_id: str, name: str, text: str, at: str, kind: str = "chat") -> int:
        with self.connect() as db:
            cursor = db.execute(
                "INSERT INTO group_messages (group_id, at, user_id, name, text, kind) VALUES (?, ?, ?, ?, ?, ?)",
                (group_id, at, user_id, name, text, kind),
            )
            message_id = cursor.lastrowid
            db.execute(
                """DELETE FROM group_messages WHERE group_id = ? AND id < (
                       SELECT id FROM group_messages WHERE group_id = ?
                       ORDER BY id DESC LIMIT 1 OFFSET ?
                   )""",
                (group_id, group_id, self.GROUP_HISTORY_LIMIT - 1),
            )
        return message_id

    def group_messages(self, group_id: str, limit: int = 20) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT * FROM (
                       SELECT id, group_id, at, user_id, name, text, kind FROM group_messages
                       WHERE group_id = ? ORDER BY id DESC LIMIT ?
                   ) ORDER BY id""",
                (group_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def last_bot_group_message(self, group_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT id, at, text, kind FROM group_messages
                   WHERE group_id = ? AND kind IN ('reply', 'proactive')
                   ORDER BY id DESC LIMIT 1""",
                (group_id,),
            ).fetchone()
        return dict(row) if row else None

    def group_pending(self, group_id: str) -> list[dict]:
        """Human messages seen since the bot last spoke in this group."""
        with self.connect() as db:
            row = db.execute(
                "SELECT COALESCE(MAX(id), 0) AS last_id FROM group_messages WHERE group_id = ? AND kind IN ('reply', 'proactive')",
                (group_id,),
            ).fetchone()
            rows = db.execute(
                """SELECT id, at, user_id, name, text FROM group_messages
                   WHERE group_id = ? AND kind = 'chat' AND id > ?
                   ORDER BY id""",
                (group_id, row["last_id"]),
            ).fetchall()
        return [dict(item) for item in rows]

    def proactive_count_since(self, group_id: str, since_at: str) -> int:
        with self.connect() as db:
            row = db.execute(
                "SELECT COUNT(*) AS total FROM group_messages WHERE group_id = ? AND kind = 'proactive' AND at >= ?",
                (group_id, since_at),
            ).fetchone()
        return row["total"]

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
        self._changed("log")

    def activity(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM activity ORDER BY id DESC LIMIT 40").fetchall()
        return [dict(row) for row in rows]
