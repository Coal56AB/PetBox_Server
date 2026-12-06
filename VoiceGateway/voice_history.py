"""Хранение последних реплик голосового диалога между запусками шлюза."""

from contextlib import closing
import json
import sqlite3
import time


class VoiceHistory:
    def __init__(self, path, *, ttl_seconds=86400, limit=128, turns=12):
        if any(type(value) is not int or value <= 0 for value in (ttl_seconds, limit, turns)):
            raise ValueError("Срок и ограничения истории должны быть положительными целыми числами")
        self.path = str(path)
        self.ttl_seconds = ttl_seconds
        self.limit = limit
        self.turns = turns
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS voice_history (
                    token TEXT PRIMARY KEY NOT NULL,
                    expires_at REAL NOT NULL,
                    turns TEXT NOT NULL
                )
            """)
            db.execute("DELETE FROM voice_history WHERE expires_at <= ?", (time.time(),))

    def load(self, token):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT turns FROM voice_history WHERE token = ? AND expires_at > ?",
                (token, time.time()),
            ).fetchone()
        return tuple(tuple(turn) for turn in json.loads(row[0])[-self.turns:]) if row else ()

    def save(self, token, history):
        now = time.time()
        turns = json.dumps(history[-self.turns:], ensure_ascii=False)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM voice_history WHERE expires_at <= ?", (now,))
            db.execute(
                "INSERT OR REPLACE INTO voice_history (token, expires_at, turns) VALUES (?, ?, ?)",
                (token, now + self.ttl_seconds, turns),
            )
            db.execute("""
                DELETE FROM voice_history WHERE rowid IN (
                    SELECT rowid FROM voice_history ORDER BY expires_at DESC, rowid DESC
                    LIMIT -1 OFFSET ?
                )
            """, (self.limit,))

    def delete(self, token):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM voice_history WHERE token = ?", (token,))
