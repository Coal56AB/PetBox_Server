"""Хранение последних реплик голосового диалога между запусками шлюза."""

from contextlib import closing
import json
import re
import sqlite3
import time

MEMORY_SECONDS = 30 * 86400
MEMORY_TURNS = 60
RECENT_TURNS = 3
RELATED_TURNS = 3


def compact(text, limit):
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    head = text[:limit // 2].rpartition(" ")[0]
    tail = text[-(limit - limit // 2 - 5):].partition(" ")[2]
    return head + " ... " + tail if head and tail else text[:limit]


def keywords(text):
    return {word[:5] for word in re.findall(r"[^\W\d_]{4,}", text.casefold().replace("ё", "е"))}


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
            db.execute("""
                CREATE TABLE IF NOT EXISTS voice_memory (
                    id INTEGER PRIMARY KEY,
                    scope TEXT NOT NULL,
                    token TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    question TEXT NOT NULL,
                    answer TEXT NOT NULL
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS voice_memory_scope ON voice_memory (scope, id)")
            db.execute("DELETE FROM voice_memory WHERE expires_at <= ?", (time.time(),))

    def remember_exchange(self, scope, token, question, answer):
        question, answer = compact(question, 260), compact(answer, 340)
        if not question or not answer:
            return
        now = time.time()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM voice_memory WHERE expires_at <= ?", (now,))
            db.execute("INSERT INTO voice_memory (scope, token, expires_at, question, answer) VALUES (?, ?, ?, ?, ?)",
                       (scope, token, now + MEMORY_SECONDS, question, answer))
            db.execute("""
                DELETE FROM voice_memory WHERE id IN (
                    SELECT id FROM voice_memory WHERE scope = ? ORDER BY id DESC LIMIT -1 OFFSET ?
                )
            """, (scope, MEMORY_TURNS))

    def recall(self, scope, token, question):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""
                SELECT id, question, answer FROM voice_memory
                WHERE scope = ? AND token <> ? AND expires_at > ?
                ORDER BY id DESC LIMIT ?
            """, (scope, token, time.time(), MEMORY_TURNS)).fetchall()
        words = keywords(question)
        related = ((len(words & keywords(previous + " " + answer)), index, previous, answer)
                   for index, previous, answer in rows[RECENT_TURNS:])
        older = [(index, previous, answer) for score, index, previous, answer in
                 sorted(related, reverse=True)[:RELATED_TURNS] if score]
        return [{"question": previous, "answer": answer}
                for _, previous, answer in sorted(rows[:RECENT_TURNS] + older)]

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
