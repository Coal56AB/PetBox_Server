"""Хранение последних реплик голосового диалога между запусками шлюза."""

from contextlib import closing
import json
import re
import sqlite3
import sys
from threading import Condition, Thread
import time

MEMORY_SECONDS = 365 * 86400
MEMORY_TURNS = 1024
MEMORY_RECENT_RAW = 48
MEMORY_BATCH = 8
MEMORY_TOPIC_LIMIT = 128
MEMORY_DIGEST_CHARS = 2800
MEMORY_TOPIC_CHARS = 600
MEMORY_PROMPT_CHARS = 6000
RECENT_TURNS = 6
RELATED_TURNS = 4
RELATED_TOPICS = 4
MEMORY_IDLE_SECONDS = 45
MEMORY_RETRY_SECONDS = 300
WEB_HISTORY_TURNS = 64
WEB_HISTORY_BYTES = 700_000


def compact(text, limit):
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    head = text[:limit // 2].rpartition(" ")[0]
    tail = text[-(limit - limit // 2 - 5):].partition(" ")[2]
    return head + " ... " + tail if head and tail else text[:limit]


MEMORY_STOP_WORDS = set("что как это кто где когда какой какая какое какие мне меня мой моя мое мы тут там помнишь вспомни скажи расскажи запомни запомнила знаешь дальше еще уже был была было были есть про для или если вот очень спасибо".split())


def keywords(text):
    terms = set()
    for word in re.findall(r"[^\W\d_]{3,}|\d{2,}", text.casefold().replace("ё", "е")):
        if word in MEMORY_STOP_WORDS:
            continue
        terms.add("=" + word)
        terms.add(word if word.isdecimal() else word[:4 if len(word) > 4 else 3])
    return terms


def index_terms(text):
    return " ".join(sorted(keywords(text)))


def relevance(terms, direct, previous):
    terms = set(terms.split())
    return sum(6 if word.startswith("=") else 2 for word in direct & terms) + sum(
        2 if word.startswith("=") else 1 for word in (previous - direct) & terms)


def memory_summary(value):
    if not isinstance(value, dict) or set(value) != {"digest", "topics"}:
        raise ValueError("Некорректное резюме памяти")
    digest, topics = value["digest"], value["topics"]
    if not isinstance(digest, str) or not isinstance(topics, list) or len(topics) > MEMORY_BATCH:
        raise ValueError("Некорректное резюме памяти")
    validated = []
    for topic in topics:
        if not isinstance(topic, dict) or set(topic) != {"title", "summary", "aliases"}:
            raise ValueError("Некорректная тема памяти")
        title, summary, aliases = topic["title"], topic["summary"], topic["aliases"]
        if (not isinstance(title, str) or not isinstance(summary, str) or not isinstance(aliases, list) or
                len(aliases) > 16 or any(not isinstance(alias, str) for alias in aliases)):
            raise ValueError("Некорректная тема памяти")
        title, summary = compact(title, 100), compact(summary, MEMORY_TOPIC_CHARS)
        if not title or not summary:
            raise ValueError("Пустая тема памяти")
        terms = index_terms(" ".join([title, summary] + [compact(alias, 100) for alias in aliases]))
        validated.append((title, summary, terms))
    digest = compact(digest, MEMORY_DIGEST_CHARS)
    if not digest and not validated:
        raise ValueError("Пустое резюме памяти")
    return digest, validated


class VoiceHistory:
    def __init__(self, path, *, ttl_seconds=86400, limit=128, turns=12):
        if any(type(value) is not int or value <= 0 for value in (ttl_seconds, limit, turns)):
            raise ValueError("Срок и ограничения истории должны быть положительными целыми числами")
        self.path = str(path)
        self.ttl_seconds = ttl_seconds
        self.limit = limit
        self.turns = turns
        self.worker = None
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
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
                    answer TEXT NOT NULL,
                    search_terms TEXT NOT NULL
                )
            """)
            # Старые записи сохраняют прежнюю принадлежность профилям и новый срок хранения.
            if "search_terms" not in {row[1] for row in db.execute("PRAGMA table_info(voice_memory)")}:
                db.execute("ALTER TABLE voice_memory ADD COLUMN search_terms TEXT NOT NULL DEFAULT ''")
                rows = db.execute("SELECT id, question, answer FROM voice_memory").fetchall()
                db.executemany("UPDATE voice_memory SET search_terms=?, expires_at=expires_at+? WHERE id=?",
                               [(index_terms(question + " " + answer), MEMORY_SECONDS - 30 * 86400, index)
                                for index, question, answer in rows])
            db.execute("CREATE INDEX IF NOT EXISTS voice_memory_scope ON voice_memory (scope, id)")
            db.execute("DELETE FROM voice_memory WHERE expires_at <= ?", (time.time(),))
            db.execute("""
                CREATE TABLE IF NOT EXISTS voice_memory_digest (
                    scope TEXT PRIMARY KEY NOT NULL,
                    revision INTEGER NOT NULL,
                    expires_at REAL NOT NULL,
                    summary TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS voice_memory_topics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    search_terms TEXT NOT NULL
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS voice_memory_topics_scope ON voice_memory_topics (scope, id)")
            db.execute("DELETE FROM voice_memory_digest WHERE expires_at<=?", (time.time(),))
            db.execute("DELETE FROM voice_memory_topics WHERE expires_at<=?", (time.time(),))
            # Старый индекс содержал лишь префиксы. Исходные реплики и псевдонимы тем сохраняются.
            rows = db.execute("SELECT id, question, answer FROM voice_memory WHERE instr(search_terms,'=')=0").fetchall()
            db.executemany("UPDATE voice_memory SET search_terms=? WHERE id=?",
                           [(index_terms(question + " " + answer), index) for index, question, answer in rows])
            topics = db.execute("SELECT id, title, summary, search_terms FROM voice_memory_topics WHERE instr(search_terms,'=')=0").fetchall()
            db.executemany("UPDATE voice_memory_topics SET search_terms=? WHERE id=?",
                           [(" ".join(sorted(set(terms.split()) | keywords(title + " " + summary))), index)
                            for index, title, summary, terms in topics])

    def remember_exchange(self, scope, token, question, answer):
        question, answer = compact(question, 4096), compact(answer, 4096)
        if not question or not answer:
            return
        now = time.time()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM voice_memory WHERE expires_at <= ?", (now,))
            db.execute("DELETE FROM voice_memory_digest WHERE expires_at<=?", (now,))
            db.execute("DELETE FROM voice_memory_topics WHERE expires_at<=?", (now,))
            db.execute("INSERT INTO voice_memory (scope, token, expires_at, question, answer, search_terms) "
                       "VALUES (?, ?, ?, ?, ?, ?)",
                       (scope, token, now + MEMORY_SECONDS, question, answer, index_terms(question + " " + answer)))
            db.execute("""
                DELETE FROM voice_memory WHERE id IN (
                    SELECT id FROM voice_memory WHERE scope = ? ORDER BY id DESC LIMIT -1 OFFSET ?
                )
            """, (scope, MEMORY_TURNS))
        if self.worker is not None:
            self.worker.note()

    def recall(self, scope, token, question, history=None):
        now = time.time()
        words = keywords(question)
        previous = keywords(history[-1][0]) if history else set()
        with closing(sqlite3.connect(self.path)) as db:
            raw = db.execute("""
                SELECT id, token, search_terms FROM voice_memory
                WHERE scope = ? AND expires_at > ?
                ORDER BY id DESC LIMIT ?
            """, (scope, now, MEMORY_TURNS)).fetchall()
            # Последние реплики текущего сеанса уже находятся в обычной истории.
            current = set([row[0] for row in raw if row[1] == token][:self.turns])
            if history is not None:
                current = set()
                remaining_history = [(compact(q, 4096), compact(a, 4096)) for q, a in history]
                for index, q, a in db.execute("SELECT id, question, answer FROM voice_memory "
                                              "WHERE scope=? AND token=? AND expires_at>? ORDER BY id DESC LIMIT ?",
                                              (scope, token, now, self.turns)):
                    if (q, a) in remaining_history:
                        current.add(index)
                        remaining_history.remove((q, a))
            rows = [(index, terms) for index, _, terms in raw if index not in current]
            related = ((relevance(terms, words, previous), index) for index, terms in rows[RECENT_TURNS:])
            selected = [index for index, _ in rows[:RECENT_TURNS]]
            selected.extend(index for score, index in sorted(related, reverse=True)[:RELATED_TURNS] if score)
            passages = []
            if selected:
                arguments = ",".join("?" for _ in selected)
                passages = db.execute(f"SELECT id, question, answer FROM voice_memory WHERE scope=? AND id IN ({arguments})",
                                      (scope, *selected)).fetchall()
            digest = db.execute("SELECT summary FROM voice_memory_digest WHERE scope=? AND expires_at>?",
                                (scope, now)).fetchone()
            topics = db.execute("""
                SELECT id, title, summary, search_terms FROM voice_memory_topics
                WHERE scope=? AND expires_at>? ORDER BY id DESC LIMIT ?
            """, (scope, now, MEMORY_TOPIC_LIMIT)).fetchall()
        recent = {index for index, _ in rows[:RECENT_TURNS]}
        selected_topics = sorted(((relevance(terms, words, previous), index, title, summary)
                                  for index, title, summary, terms in topics), reverse=True)[:RELATED_TOPICS]
        archive = [(score, index, {"topic": title, "summary": summary})
                   for score, index, title, summary in selected_topics if score]
        excerpts = [(index, {"question": compact(question, 900), "answer": compact(answer, 1200)})
                    for index, question, answer in passages]
        # Приоритет получают свежие реплики и долговременные факты. Общая длина контекста ограничена.
        context = [{"kind": "profile", "summary": digest[0]}] if digest and digest[0] else []
        remaining = MEMORY_PROMPT_CHARS - len(json.dumps(context, ensure_ascii=False))
        matched_archive, matched_raw = [], []
        scores = {index: relevance(terms, words, previous) for index, terms in rows if index in selected}
        recent_excerpts = sorted((item for item in excerpts if item[0] in recent), reverse=True)
        # При тесном контексте подходящая старая или свежая реплика важнее остальных свежих реплик.
        first = recent_excerpts[:1]
        matched = sorted([(scores[index], index, matched_raw, item)
                          for index, item in excerpts if scores[index] and (index, item) not in first] +
                         [(score, index, matched_archive, item) for score, index, item in archive],
                         key=lambda item: (item[0], item[1]), reverse=True)
        ordered = [(matched_raw, index, item) for index, item in first]
        ordered.extend((target, index, item) for _, index, target, item in matched)
        ordered.extend((matched_raw, index, item) for index, item in recent_excerpts[1:] if not scores[index])
        for target, index, item in ordered:
            size = len(json.dumps(item, ensure_ascii=False)) + 2
            if size <= remaining:
                target.append((index, item))
                remaining -= size
        context.extend(item for _, item in sorted(matched_archive))
        context.extend(item for _, item in sorted(matched_raw))
        return context

    def compact_memory(self, scope, summarize):
        now = time.time()
        with closing(sqlite3.connect(self.path, timeout=.1)) as db:
            count = db.execute("SELECT COUNT(*) FROM voice_memory WHERE scope=? AND expires_at>?", (scope, now)).fetchone()[0]
            if count < MEMORY_RECENT_RAW + MEMORY_BATCH:
                return False
            previous = db.execute("SELECT revision, summary, expires_at FROM voice_memory_digest WHERE scope=?", (scope,)).fetchone()
            rows = db.execute("""
                SELECT id, question, answer FROM voice_memory WHERE scope=? AND expires_at>?
                ORDER BY id LIMIT ?
            """, (scope, now, MEMORY_BATCH)).fetchall()
        revision = previous[0] if previous else 0
        prior = previous[1] if previous and previous[2] > now else ""
        turns = [{"question": compact(question, 1000), "answer": compact(answer, 1200)} for _, question, answer in rows]
        summary = summarize(prior, turns)
        if summary is None:
            return False
        digest, topics = memory_summary(summary)
        # Запрос модели не держит транзакцию. Перед удалением реплик сверяются исходные данные.
        with closing(sqlite3.connect(self.path, timeout=.1)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            latest = db.execute("SELECT revision FROM voice_memory_digest WHERE scope=?", (scope,)).fetchone()
            if (latest[0] if latest else 0) != revision:
                return False
            latest_rows = db.execute("""
                SELECT id, question, answer FROM voice_memory WHERE scope=? AND expires_at>?
                ORDER BY id LIMIT ?
            """, (scope, now, MEMORY_BATCH)).fetchall()
            if latest_rows != rows:
                return False
            expiry = time.time() + MEMORY_SECONDS
            db.execute("INSERT OR REPLACE INTO voice_memory_digest (scope, revision, expires_at, summary) VALUES (?,?,?,?)",
                       (scope, revision + 1, expiry, digest))
            db.executemany("INSERT INTO voice_memory_topics (scope, expires_at, title, summary, search_terms) VALUES (?,?,?,?,?)",
                           [(scope, expiry, title, summary, terms) for title, summary, terms in topics])
            db.executemany("DELETE FROM voice_memory WHERE scope=? AND id=?", [(scope, row[0]) for row in rows])
            db.execute("DELETE FROM voice_memory_topics WHERE expires_at<=?", (now,))
            db.execute("""
                DELETE FROM voice_memory_topics WHERE id IN (
                    SELECT id FROM voice_memory_topics WHERE scope=? ORDER BY id DESC LIMIT -1 OFFSET ?
                )
            """, (scope, MEMORY_TOPIC_LIMIT))
        return True

    def start_compactor(self, scope, summarize, fallback=None):
        if scope is not None:
            self.worker = MemoryCompactor(self, scope, summarize, fallback)

    def activity(self, active):
        if self.worker is not None:
            self.worker.activity(active)

    def close(self):
        if self.worker is not None:
            self.worker.close()

    def load(self, token, *, web=False):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT turns FROM voice_history WHERE token = ? AND expires_at > ?",
                (token, time.time()),
            ).fetchone()
        turns = WEB_HISTORY_TURNS if web else self.turns
        return tuple(tuple(turn) for turn in json.loads(row[0])[-turns:]) if row else ()

    def save(self, token, history, *, web=False):
        now = time.time()
        selected = history[-(WEB_HISTORY_TURNS if web else self.turns):]
        turns = json.dumps(selected, ensure_ascii=False)
        # История веб-чата помещается в ограниченный ответ портала.
        while web and len(selected) > 1 and len(turns.encode("utf-8")) > WEB_HISTORY_BYTES:
            selected = selected[1:]
            turns = json.dumps(selected, ensure_ascii=False)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM voice_history WHERE expires_at <= ?", (now,))
            db.execute(
                "INSERT OR REPLACE INTO voice_history (token, expires_at, turns) VALUES (?, ?, ?)",
                (token, now + (MEMORY_SECONDS if web else self.ttl_seconds), turns),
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


class MemoryCompactor:
    """Один работник профиля, который запускается после паузы голосовых запросов."""

    def __init__(self, store, scope, summarize, fallback):
        self.store = store
        self.scope = scope
        self.summarizers = (summarize,) if fallback is None else (summarize, fallback)
        self.provider = 0
        self.attempted = False
        self.condition = Condition()
        self.last_activity = time.monotonic()
        self.active = False
        self.closed = False
        self.thread = Thread(target=self._run, name="voice-memory", daemon=True)
        self.thread.start()

    def note(self):
        with self.condition:
            self.last_activity = time.monotonic()
            self.condition.notify()

    def activity(self, active):
        with self.condition:
            self.active = active
            self.last_activity = time.monotonic()
            self.condition.notify()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify()
        self.thread.join(timeout=10)

    def _summarize_if_idle(self, previous, turns):
        with self.condition:
            if self.closed or self.active or time.monotonic() - self.last_activity < MEMORY_IDLE_SECONDS:
                return None
        self.attempted = True
        return self.summarizers[self.provider](previous, turns)

    def _run(self):
        next_attempt = 0
        while True:
            with self.condition:
                while not self.closed:
                    if self.active:
                        self.condition.wait()
                        continue
                    delay = max(next_attempt, self.last_activity + MEMORY_IDLE_SECONDS) - time.monotonic()
                    if delay <= 0:
                        break
                    self.condition.wait(delay)
                if self.closed:
                    return
            self.attempted = False
            try:
                compacted = self.store.compact_memory(self.scope, self._summarize_if_idle)
            except Exception as error:
                print(f"Сводка памяти голоса: {type(error).__name__}", file=sys.stderr)
                compacted = False
                if self.attempted and len(self.summarizers) > 1:
                    # Другой разрешённый поставщик получает попытку только после следующей паузы.
                    self.provider = 1 - self.provider
            if compacted:
                self.provider = 0
            next_attempt = time.monotonic() + (MEMORY_IDLE_SECONDS if compacted else MEMORY_RETRY_SECONDS)
