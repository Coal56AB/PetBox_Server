"""Сервер личных сообщений PetBox. Файл конфигурации передается первым аргументом.

listen задает host, port, cert и key; data_dir задает каталог данных.
devices сопоставляет ID устройств с полями token, peer и inbox.
mqtt задает library, host, port, ca, username и password службы доставки.
Необязательный tts_command задает массив аргументов программы синтеза.
Она принимает текст UTF-8 на stdin и выводит моно PCM16 16 кГц WAV на stdout.
Необязательный stt_command принимает WAV на stdin и выводит текст UTF-8 на stdout.
consent_required=false оставляет прежнее поведение изолированного стенда.
Относительные пути отсчитываются от файла конфигурации.
"""

import base64
import binascii
import contextlib
import ctypes
import ctypes.util
import hashlib
import hmac
import io
import json
import logging
import os
import queue
import re
import shutil
import signal
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

if __package__:
    from .https_server import BoundedHttpServer
    from .diagnostics_archive import DiagnosticsArchive, InvalidBatch, DIAGNOSTICS_BODY_BYTES, DIAGNOSTICS_MEDIA
else:
    from https_server import BoundedHttpServer
    from diagnostics_archive import DiagnosticsArchive, InvalidBatch, DIAGNOSTICS_BODY_BYTES, DIAGNOSTICS_MEDIA


IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,36}")
MESSAGE_PATH = re.compile(r"/messages/([A-Za-z0-9_-]{1,36})(?:/(audio|received))?")
MESSAGE_BYTES = 512
TEXT_BYTES = 96
REACTION_TEXTS = {"Сердечко", "Обнимаю", "Цветок для тебя", "Целую 😘"}
WAV_RATE = 16000
WAV_FRAMES = WAV_RATE * 60
WAV_BYTES = WAV_FRAMES * 2 + 1024
TTS_TIMEOUT = 3
STT_TIMEOUT = 8
STT_TEXT_BYTES = 1024
MESSAGE_LOCK_COUNT = 32
JSON_SAFE_INTEGER = (1 << 53) - 1
MAX_PAIR_REVISION = (1 << 32) - 1
CHANGE_SIGNAL = b'{"event":"messages_changed"}'
PAIR_SIGNAL = b'{"event":"pair_changed"}'
WISH_GREETING = re.compile(
    r"^(?:с днем рождения|с новым годом|с праздником|спокойной ночи|доброе утро|"
    r"с добрым утром|доброй ночи|сладких снов|хорошего дня|хорошего вечера|"
    r"приятного аппетита|удачи)(?:\b|$)")
WISH_VERB = re.compile(r"^(?:дорогая\s+\w+[,!]?\s+|от души\s+)?"
                       r"(?:желаю|поздравляю|хочу пожелать|хочу поздравить)\b")
VOCATIVE = re.compile(r"^(?:(?:дорогая|дорогой)\s+)?[а-я-]+,\s+")
STT_VOCATIVE = re.compile(r"^(?:(?:дорогая|дорогой)\s+)?([а-я-]{2,24})\s+")
WISH_NEGATION = re.compile(r"\bне\s+(?:хочу\s+)?(?:желаю|пожелать|поздравляю|поздравить|поздравлять)\b")
STT_NON_NAMES = {
    "без", "вот", "выражение", "говорил", "говорила", "говорит", "ей", "ему", "или", "как", "мне",
    "мы", "на", "написал", "написала", "напиши", "не", "но", "он", "она", "они", "оно", "передай",
    "передал", "передала", "передать", "про", "сказал", "сказала", "сказали", "сказать", "скажи",
    "скажите", "слова", "слышал", "слышала", "сообщение", "тебе", "ты", "фраза", "цитата", "цитирую",
    "что", "это",
}


class RequestError(Exception):
    def __init__(self, status, code, body=None):
        super().__init__(code)
        self.status = status
        self.body = body


def fail(status, code):
    raise RequestError(status, code)


def valid_id(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


def unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def encode(body):
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def validate_metadata(data, sender, peer):
    try:
        body = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object)
    except (UnicodeError, ValueError, RecursionError):
        fail(400, "invalid_json")
    if not isinstance(body, dict) or type(body.get("version")) is not int or body["version"] != 1:
        fail(400, "invalid_version")
    if body.get("sender_id") != sender or body.get("recipient_id") != peer:
        fail(403, "invalid_pair")

    message_id, kind = body.get("id"), body.get("type")
    text, audio_id, reply_to = body.get("text"), body.get("audio_id"), body.get("reply_to")
    created, duration = body.get("created_at"), body.get("duration_ms", 0)
    if not valid_id(message_id) or kind not in ("auto", "message", "wish"):
        fail(400, "invalid_message")
    if reply_to is not None and not valid_id(reply_to):
        fail(400, "invalid_reply")
    if audio_id is not None and (not valid_id(audio_id) or audio_id != message_id):
        fail(400, "invalid_audio_id")
    if type(created) is not int or not 0 <= created <= JSON_SAFE_INTEGER:
        fail(400, "invalid_time")
    if type(duration) is not int or not 0 <= duration <= 60000:
        fail(400, "invalid_duration")
    if text is not None:
        try:
            valid_text = isinstance(text, str) and "\0" not in text and len(text.encode("utf-8")) <= TEXT_BYTES
        except UnicodeError:
            valid_text = False
        if not valid_text:
            fail(400, "invalid_text")
    if not text and not audio_id:
        fail(400, "empty_message")
    return {
        "version": 1, "id": message_id, "type": kind,
        "sender_id": sender, "recipient_id": peer, "reply_to": reply_to,
        "created_at": created, "text": text or None, "audio_id": audio_id, "duration_ms": duration,
    }


def wav_duration(data):
    try:
        with wave.open(io.BytesIO(data), "rb") as sound:
            frames = sound.getnframes()
            if (sound.getnchannels(), sound.getsampwidth(), sound.getframerate()) != (1, 2, WAV_RATE):
                raise ValueError("pcm format")
            if not 0 < frames <= WAV_FRAMES or len(sound.readframes(frames)) != frames * 2:
                raise ValueError("pcm length")
    except (ValueError, wave.Error, EOFError):
        fail(400, "invalid_wav")
    return (frames * 1000 + WAV_RATE // 2) // WAV_RATE


def read_process_output(stream, limit, result):
    with stream:
        try:
            result.put(stream.read(limit + 1))
        except OSError:
            result.put(None)


def run_audio_command(command, source, limit, timeout):
    result = queue.Queue(maxsize=1)
    deadline = time.monotonic() + timeout
    process = subprocess.Popen(command, stdin=source, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, shell=False)
    try:
        threading.Thread(target=read_process_output, args=(process.stdout, limit, result), daemon=True).start()
        data = result.get(timeout=max(0, deadline - time.monotonic()))
        if data is None or len(data) > limit or process.wait(timeout=max(0, deadline - time.monotonic())):
            raise ValueError("invalid command output")
        return data
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def synthesize(command, text):
    try:
        with tempfile.TemporaryFile() as source:
            source.write(text.encode("utf-8"))
            source.seek(0)
            data = run_audio_command(command, source, WAV_BYTES, TTS_TIMEOUT)
        duration = wav_duration(data)
    except (OSError, ValueError, queue.Empty, subprocess.TimeoutExpired, RequestError):
        fail(503, "tts_failed")

    # Канонический заголовок совместим с проигрывателем PetBox.
    output = io.BytesIO()
    with wave.open(io.BytesIO(data), "rb") as sound, wave.open(output, "wb") as target:
        target.setparams(sound.getparams())
        target.writeframes(sound.readframes(sound.getnframes()))
    return output.getvalue(), duration


def recognize(command, wav):
    try:
        with wav.open("rb") as source:
            text = run_audio_command(command, source, STT_TEXT_BYTES, STT_TIMEOUT).decode("utf-8")
        return "" if "\0" in text else text
    except (OSError, ValueError, queue.Empty, subprocess.TimeoutExpired):
        return ""


def automatic_type(text, recognized=False):
    normalized = " ".join(text.lower().replace("ё", "е").split())
    if WISH_NEGATION.search(normalized):
        return "message"
    normalized = VOCATIVE.sub("", normalized, count=1)
    if WISH_GREETING.match(normalized) or WISH_VERB.match(normalized):
        return "wish"
    if recognized:
        address = STT_VOCATIVE.match(normalized)
        if address and address[1] not in STT_NON_NAMES:
            remainder = normalized[address.end():]
            if WISH_GREETING.match(remainder) or WISH_VERB.match(remainder):
                return "wish"
    return "message"


class Archive:
    def __init__(self, path, tts_command=None, consent_required=True, stt_command=None):
        self.tts_command = tts_command
        self.stt_command = stt_command
        self.consent_required = consent_required
        # Повторы одного ID выполняются по очереди без списка блокировок на все сообщения.
        self.message_locks = [threading.Lock() for _ in range(MESSAGE_LOCK_COUNT)]
        self.audio = path / "audio"
        self.diagnostics = DiagnosticsArchive(path / "diagnostics")
        self.audio.mkdir(parents=True, exist_ok=True)
        self.path = path / "history.sqlite3"
        with self.database() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS uploads (
                    id TEXT PRIMARY KEY, sender TEXT NOT NULL, digest BLOB NOT NULL, duration_ms INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
                    sender TEXT NOT NULL, recipient TEXT NOT NULL, body BLOB NOT NULL,
                    audio INTEGER NOT NULL, received INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS incoming ON messages(recipient, seq);
                CREATE TABLE IF NOT EXISTS outbox (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT NOT NULL, body BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS outbox_topic ON outbox(topic, seq);
                CREATE TABLE IF NOT EXISTS pairs (
                    first TEXT NOT NULL, second TEXT NOT NULL, revision INTEGER NOT NULL,
                    first_consent INTEGER NOT NULL, second_consent INTEGER NOT NULL,
                    PRIMARY KEY(first, second)
                );
            """)
        with self.database(write=True) as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(messages)")}
            if "tts_source" not in columns:
                db.execute("ALTER TABLE messages ADD COLUMN tts_source BLOB")
            if "auto_source" not in columns:
                db.execute("ALTER TABLE messages ADD COLUMN auto_source BLOB")
            uploads = {row["name"] for row in db.execute("PRAGMA table_info(uploads)")}
            if "revision" not in uploads:
                db.execute("ALTER TABLE uploads ADD COLUMN revision INTEGER")
            if "recipient" not in uploads:
                db.execute("ALTER TABLE uploads ADD COLUMN recipient TEXT")
            db.execute("UPDATE outbox SET body = ? WHERE body NOT IN (?, ?)",
                       (CHANGE_SIGNAL, CHANGE_SIGNAL, PAIR_SIGNAL))

    @contextlib.contextmanager
    def database(self, write=False, snapshot=False):
        with contextlib.closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                elif snapshot:
                    db.execute("BEGIN")
                yield db

    def pair_state(self, db, device, peer):
        first, second = sorted((device, peer))
        row = db.execute("SELECT * FROM pairs WHERE first = ? AND second = ?", (first, second)).fetchone()
        flags = ((bool(row["first_consent"]), bool(row["second_consent"])) if row else
                 (not self.consent_required, not self.consent_required))
        own, other = flags if device == first else flags[::-1]
        return {"peer": peer, "revision": row["revision"] if row else 0,
                "consent": own, "peer_consent": other}

    def pair(self, device, peer):
        with self.database() as db:
            return self.pair_state(db, device, peer)

    def update_pair(self, device, peer, revision, consent, peer_topic=None):
        with self.database(write=True) as db:
            state = self.pair_state(db, device, peer)
            if revision != state["revision"]:
                raise RequestError(409, "pair_revision", state)
            other = state["peer_consent"] if consent else False
            if state["consent"] == consent and state["peer_consent"] == other:
                return state
            # Последняя ревизия остается доступной для отмены согласия.
            if revision == MAX_PAIR_REVISION or (consent and revision == MAX_PAIR_REVISION - 1):
                fail(503, "pair_revision_exhausted")
            first, second = sorted((device, peer))
            first_consent, second_consent = (consent, other) if device == first else (other, consent)
            db.execute("""INSERT INTO pairs VALUES(?,?,?,?,?)
                          ON CONFLICT(first,second) DO UPDATE SET revision=excluded.revision,
                              first_consent=excluded.first_consent, second_consent=excluded.second_consent""",
                       (first, second, revision + 1, first_consent, second_consent))
            if peer_topic:
                db.execute("INSERT INTO outbox(topic,body) VALUES(?,?)", (peer_topic, PAIR_SIGNAL))
            return {"peer": peer, "revision": revision + 1, "consent": consent, "peer_consent": other}

    def require_pair(self, db, device, peer, revision=None, writing=False):
        state = self.pair_state(db, device, peer)
        if not (state["consent"] and state["peer_consent"]):
            fail(403, "pair_inactive")
        # Только исходный стенд без записей согласия принимает старые запросы без ревизии.
        if writing and revision is None and (self.consent_required or state["revision"] != 0):
            fail(400, "pair_revision_required")
        if revision is not None and revision != state["revision"]:
            fail(409, "pair_revision")
        return state["revision"]

    def audio_path(self, message_id):
        return self.audio / ("audio." + message_id.encode("ascii").hex() + ".wav")

    def stored_audio_path(self, message_id):
        current = self.audio_path(message_id)
        if current.is_file():
            return current
        # Старые имена сверяются посимвольно даже на регистронезависимом томе.
        legacy = message_id + ".wav"
        return next((path for path in self.audio.iterdir() if path.name == legacy and path.is_file()), current)

    def stage_audio(self, message_id, sender, peer, data, revision=None):
        duration = wav_duration(data)
        digest = hashlib.sha256(data).digest()
        destination = self.audio_path(message_id)
        with self.database(write=True) as db:
            current = self.require_pair(db, sender, peer, revision, writing=True)
            row = db.execute("SELECT * FROM uploads WHERE id = ?", (message_id,)).fetchone()
            if row and (row["sender"] != sender or row["digest"] != digest or row["recipient"] not in (None, peer)):
                fail(409, "id_conflict")
            existing = db.execute("SELECT sender,recipient,audio FROM messages WHERE id = ?", (message_id,)).fetchone()
            if existing and (existing["sender"] != sender or existing["recipient"] != peer or not existing["audio"] or not row):
                fail(409, "id_conflict")
            already_staged = bool(row and self.stored_audio_path(message_id).is_file())
            if not already_staged:
                self.write_audio(destination, data)
            if not row:
                db.execute("INSERT INTO uploads VALUES(?,?,?,?,?,?)", (message_id, sender, digest, duration, current, peer))
            elif row["revision"] != current or row["recipient"] != peer:
                db.execute("UPDATE uploads SET revision = ?, recipient = ? WHERE id = ?", (current, peer, message_id))
        return not already_staged

    def write_audio(self, destination, data):
        pending = tempfile.NamedTemporaryFile(dir=self.audio, delete=False)
        path = Path(pending.name)
        try:
            with pending:
                pending.write(data)
                pending.flush()
                os.fsync(pending.fileno())
            os.replace(path, destination)
            if hasattr(os, "O_DIRECTORY"):
                directory = os.open(self.audio, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            path.unlink(missing_ok=True)

    def inspect_store(self, db, message, revision, auto_source, synthesize_text):
        message_id, sender, peer = (message[key] for key in ("id", "sender_id", "recipient_id"))
        current = self.require_pair(db, sender, peer, revision, writing=True)
        existing = db.execute("SELECT body,received,tts_source,auto_source FROM messages WHERE id = ?",
                              (message_id,)).fetchone()
        if existing:
            state = "device_saved" if existing["received"] else "server_saved"
            if existing["auto_source"] is not None:
                if existing["auto_source"] != auto_source:
                    fail(409, "id_conflict")
                return current, None, state
            if auto_source is not None:
                # Прежний сервер разбирал auto как обычное сообщение.
                message = dict(message, type="message")
            if existing["tts_source"] is not None:
                if existing["tts_source"] != encode(message):
                    fail(409, "id_conflict")
                return current, None, state
        if message["reply_to"]:
            original = self.participant(db, message["reply_to"], sender)
            if original["sender"] != peer or original["recipient"] != sender:
                fail(403, "invalid_reply")
        upload = None
        if message["audio_id"] or (synthesize_text and not existing):
            upload = db.execute("SELECT * FROM uploads WHERE id = ?", (message_id,)).fetchone()
        if message["audio_id"]:
            if (not upload or upload["sender"] != sender or upload["recipient"] not in (None, peer)
                    or not self.stored_audio_path(message_id).is_file()):
                fail(409, "audio_missing")
            if upload["revision"] != current and (current != 0 or self.consent_required):
                fail(409, "audio_revision")
            if message["duration_ms"] and abs(message["duration_ms"] - upload["duration_ms"]) > 1:
                fail(400, "duration_mismatch")
        elif upload:
            fail(409, "id_conflict")
        if existing:
            if upload:
                message = dict(message, duration_ms=upload["duration_ms"])
            if existing["body"] != encode(message):
                fail(409, "id_conflict")
            return current, None, state
        return current, upload, None

    def store(self, message, topic, revision=None, *, text_only=False, sender_topic=None):
        message_id, sender, peer = (message[key] for key in ("id", "sender_id", "recipient_id"))
        with self.message_locks[hash(message_id) % MESSAGE_LOCK_COUNT]:
            auto_source = encode(message) if message["type"] == "auto" else None
            reaction = message["type"] == "wish" and message["text"] in REACTION_TEXTS
            synthesize_text = bool(not text_only and not reaction and not message["audio_id"] and
                                   message["text"] and self.tts_command)
            with self.database(snapshot=True) as db:
                current, upload, existing = self.inspect_store(db, message, revision, auto_source, synthesize_text)
            if existing:
                return False, existing

            # Внешние команды не держат транзакцию и не задерживают отзыв согласия.
            prepared = dict(message)
            if upload:
                prepared["duration_ms"] = upload["duration_ms"]
            if auto_source is not None:
                text = message["text"]
                from_audio = bool(not text and upload and self.stt_command)
                if from_audio:
                    text = recognize(self.stt_command, self.stored_audio_path(message_id))
                prepared["type"] = automatic_type(text or "", from_audio)

            tts_source, generated, preparation_error = None, None, None
            if synthesize_text:
                if auto_source is None:
                    tts_source = encode(message)
                try:
                    generated, duration = synthesize(self.tts_command, message["text"])
                    prepared.update(audio_id=message_id, duration_ms=duration)
                except RequestError as error:
                    preparation_error = error
            payload = encode(prepared)

            with self.database(write=True) as db:
                _, current_upload, existing = self.inspect_store(db, message, current, auto_source, synthesize_text)
                if existing:
                    return False, existing
                if current_upload != upload:
                    fail(409, "audio_changed")
                if preparation_error:
                    raise preparation_error
                if len(payload) > MESSAGE_BYTES:
                    fail(413, "metadata_too_large")
                if generated is not None:
                    self.write_audio(self.audio_path(message_id), generated)
                db.execute("""INSERT INTO messages(id,sender,recipient,body,audio,tts_source,auto_source)
                             VALUES(?,?,?,?,?,?,?)""",
                           (message_id, sender, peer, payload, bool(prepared["audio_id"]), tts_source, auto_source))
                db.execute("INSERT INTO outbox(topic,body) VALUES(?,?)", (topic, CHANGE_SIGNAL))
                if sender_topic and sender_topic != topic:
                    db.execute("INSERT INTO outbox(topic,body) VALUES(?,?)", (sender_topic, CHANGE_SIGNAL))
        return True, "server_saved"

    @staticmethod
    def participant(db, message_id, device):
        row = db.execute("SELECT * FROM messages WHERE id = ? AND (sender = ? OR recipient = ?)",
                         (message_id, device, device)).fetchone()
        if not row:
            fail(404, "not_found")
        return row

    def state(self, message_id, device, peer):
        with self.database(snapshot=True) as db:
            self.require_pair(db, device, peer)
            row = self.participant(db, message_id, device)
            self.require_participants(row, device, peer)
        return {"message": json.loads(row["body"]), "state": "device_saved" if row["received"] else "server_saved"}

    def received(self, message_id, device, peer):
        with self.database(write=True) as db:
            self.require_pair(db, device, peer)
            row = self.participant(db, message_id, device)
            self.require_participants(row, device, peer)
            if row["recipient"] != device:
                fail(403, "not_recipient")
            db.execute("UPDATE messages SET received = 1 WHERE id = ?", (message_id,))

    def download(self, message_id, device, peer):
        with self.database(snapshot=True) as db:
            self.require_pair(db, device, peer)
            row = self.participant(db, message_id, device)
            self.require_participants(row, device, peer)
        if not row["audio"]:
            fail(404, "not_found")
        return self.stored_audio_path(message_id)

    @staticmethod
    def require_participants(row, device, peer):
        if {row["sender"], row["recipient"]} != {device, peer}:
            fail(404, "not_found")

    def page(self, device, peer, after, limit, *, direction="received", before=0):
        with self.database(snapshot=True) as db:
            self.require_pair(db, device, peer)
            if direction == "both":
                rows = db.execute("""SELECT seq,body,received FROM messages
                                     WHERE ((sender=? AND recipient=?) OR (sender=? AND recipient=?))
                                     AND (?=0 OR seq<?) ORDER BY seq DESC LIMIT ?""",
                                  (device, peer, peer, device, before, before, limit + 1)).fetchall()
                previous = rows[limit - 1]["seq"] if len(rows) > limit else None
                entries = [dict(json.loads(row["body"]), seq=row["seq"],
                                state="device_saved" if row["received"] else "server_saved")
                           for row in reversed(rows[:limit])]
                return {"messages": entries, "previous_cursor": previous}
            recipient, sender = (peer, device) if direction == "sent" else (device, peer)
            rows = db.execute("""SELECT seq,body FROM messages
                                 WHERE recipient = ? AND sender = ? AND seq > ? ORDER BY seq LIMIT ?""",
                              (recipient, sender, after, limit)).fetchall()
        return {"messages": [json.loads(row["body"]) for row in rows],
                "next_cursor": rows[-1]["seq"] if rows else after}

    def publish_pending(self, publish, stopped):
        after = through = 0
        while not stopped.is_set():
            try:
                with self.database() as db:
                    if through:
                        # Обход ограничен снимком очереди. В каждой теме первым остаётся старейшее событие.
                        row = db.execute("""SELECT seq,topic,body FROM outbox AS pending
                            WHERE seq > ? AND seq <= ? AND NOT EXISTS (
                                SELECT 1 FROM outbox AS earlier
                                WHERE earlier.topic = pending.topic AND earlier.seq < pending.seq
                            ) ORDER BY seq LIMIT 1""", (after, through)).fetchone()
                    else:
                        row = db.execute("SELECT seq,topic,body FROM outbox ORDER BY seq LIMIT 1").fetchone()
                if not row:
                    stopped.wait(2 if through else 0.25)
                    after = through = 0
                    continue
                signal = PAIR_SIGNAL if row["body"] == PAIR_SIGNAL else CHANGE_SIGNAL
                if publish(row["topic"], signal):
                    with self.database(write=True) as db:
                        db.execute("DELETE FROM outbox WHERE seq = ?", (row["seq"],))
                elif not through:
                    with self.database() as db:
                        through = db.execute("SELECT MAX(seq) FROM outbox").fetchone()[0]
                if through:
                    after = row["seq"]
            except (OSError, sqlite3.Error):
                logging.warning("Не удалось обработать очередь доставки")
                stopped.wait(2)


class Mosquitto:
    # Константы MOSQ_OPT_PROTOCOL_VERSION и MQTT_PROTOCOL_V5 из mosquitto.h.
    PROTOCOL_OPTION = 1
    PROTOCOL_VERSION = 5
    ACK = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
                           ctypes.c_int, ctypes.c_void_p)

    def __init__(self, options, cafile):
        library = options.get("library") or ctypes.util.find_library("mosquitto")
        if not library:
            raise ValueError("Не найдена libmosquitto")
        self.lib = ctypes.CDLL(library)
        self.host = options["host"].encode("ascii")
        self.port = int(options.get("port", 8883))
        self.ca = os.fsencode(cafile)
        self.user = options["username"].encode("utf-8")
        self.password = options["password"].encode("utf-8")
        if not 0 < self.port <= 65535 or not self.host or not self.user or not self.password:
            raise ValueError("Неверные параметры службы MQTT")
        char, ptr, integer, boolean = ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_bool
        self.bind("lib_init", integer)
        self.bind("lib_cleanup", integer)
        self.bind("new", ptr, char, boolean, ptr)
        self.bind("destroy", None, ptr)
        self.bind("int_option", integer, ptr, integer, integer)
        self.bind("tls_set", integer, ptr, char, char, char, char, ptr)
        self.bind("username_pw_set", integer, ptr, char, char)
        self.bind("connect", integer, ptr, char, integer, integer)
        self.bind("loop", integer, ptr, integer, integer)
        self.bind("publish", integer, ptr, ctypes.POINTER(integer), char, integer, ptr, integer, boolean)
        self.bind("publish_v5_callback_set", None, ptr, self.ACK)
        if self.lib.mosquitto_lib_init():
            raise RuntimeError("Инициализация libmosquitto завершилась ошибкой")

    def bind(self, name, result, *arguments):
        function = getattr(self.lib, "mosquitto_" + name)
        function.restype, function.argtypes = result, arguments

    def publish(self, topic, body):
        client = self.lib.mosquitto_new(None, True, None)
        if not client:
            return False
        ack = {}

        @self.ACK
        def published(_client, _userdata, packet_id, reason, _properties):
            ack[packet_id] = reason

        try:
            self.lib.mosquitto_publish_v5_callback_set(client, published)
            if (self.lib.mosquitto_int_option(client, self.PROTOCOL_OPTION, self.PROTOCOL_VERSION)
                    or self.lib.mosquitto_tls_set(client, self.ca, None, None, None, None)
                    or self.lib.mosquitto_username_pw_set(client, self.user, self.password)
                    or self.lib.mosquitto_connect(client, self.host, self.port, 10)):
                return False
            packet_id = ctypes.c_int()
            payload = ctypes.create_string_buffer(body)
            if self.lib.mosquitto_publish(client, ctypes.byref(packet_id), topic.encode("utf-8"),
                                          len(body), payload, 1, False):
                return False
            deadline = time.monotonic() + 5
            while packet_id.value not in ack and time.monotonic() < deadline:
                if self.lib.mosquitto_loop(client, 100, 1):
                    return False
            return ack.get(packet_id.value, 128) < 128
        finally:
            self.lib.mosquitto_destroy(client)

    def close(self):
        self.lib.mosquitto_lib_cleanup()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, _format, *_args):
        pass

    def device(self):
        try:
            scheme, value = self.headers.get("Authorization", "").split(" ", 1)
            device, token = base64.b64decode(value, validate=True).decode("utf-8").split(":", 1)
        except (ValueError, UnicodeError, binascii.Error):
            fail(401, "credentials_required")
        settings = self.server.devices.get(device)
        if scheme.lower() != "basic" or not settings or not hmac.compare_digest(
                token.encode("utf-8"), settings["token"].encode("utf-8")):
            fail(401, "credentials_required")
        return device, settings

    def body(self, maximum, media):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,8}", lengths[0]):
            fail(400, "invalid_length")
        size = int(lengths[0])
        if size > maximum:
            fail(413, "body_too_large")
        if not size:
            fail(400, "empty_body")
        if self.headers.get_content_type() != media:
            fail(415, "invalid_content_type")
        data = self.rfile.read(size)
        if len(data) != size:
            fail(400, "incomplete_body")
        return data

    def json(self, status, body):
        payload = encode(body)
        self.send_response(status)
        if status == 401:
            self.send_header("WWW-Authenticate", 'Basic realm="PetBox"')
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def page(self, query, device, peer):
        try:
            values = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=3) if query else {}
            after = values.get("after", ["0"])
            before = values.get("before", ["0"])
            limit = values.get("limit", ["8"])
            direction = values.get("direction", ["received"])
            if (any(key not in ("after", "before", "limit", "direction") for key in values) or
                    any(len(value) != 1 for value in (after, before, limit, direction))):
                raise ValueError
            after, before, limit, direction = int(after[0]), int(before[0]), int(limit[0]), direction[0]
            if (not 0 <= after <= (1 << 63) - 1 or not 0 <= before <= (1 << 63) - 1 or
                    not 1 <= limit <= 32 or direction not in ("received", "sent", "both") or
                    (direction == "both" and "after" in values) or (direction != "both" and "before" in values)):
                raise ValueError
        except ValueError:
            fail(400, "invalid_page")
        self.json(200, self.server.archive.page(device, peer, after, limit, direction=direction, before=before))

    def pair_update(self):
        try:
            data = self.body(128, "application/json")
            body = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object)
        except (ValueError, UnicodeError, RecursionError):
            fail(400, "invalid_pair_update")
        if (not isinstance(body, dict) or set(body) != {"revision", "consent"} or
                type(body["revision"]) is not int or not 0 <= body["revision"] <= MAX_PAIR_REVISION or
                type(body["consent"]) is not bool):
            fail(400, "invalid_pair_update")
        return body["revision"], body["consent"]

    def pair_revision(self):
        header = self.headers.get_all("X-PetBox-Pair-Revision", [])
        if not header:
            return None
        if len(header) != 1 or not re.fullmatch(r"[0-9]{1,10}", header[0]) or int(header[0]) > MAX_PAIR_REVISION:
            fail(400, "invalid_pair_revision")
        return int(header[0])

    def audio(self, path):
        try:
            source = path.open("rb")
        except FileNotFoundError:
            fail(404, "audio_missing")
        with source:
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            shutil.copyfileobj(source, self.wfile)

    def dispatch(self, method):
        try:
            device, settings = self.device()
            peer = settings["peer"]
            target = urlsplit(self.path)
            archive = self.server.archive
            if target.path == "/diagnostics" and method == "POST" and not target.query:
                try:
                    archive.diagnostics.append(device, self.body(DIAGNOSTICS_BODY_BYTES, DIAGNOSTICS_MEDIA))
                except InvalidBatch:
                    fail(400, "invalid_diagnostics_batch")
                self.json(200, {"stored": True})
                return
            if target.path == "/pair" and not target.query:
                if method == "GET":
                    self.json(200, archive.pair(device, peer))
                    return
                if method == "PUT":
                    revision, consent = self.pair_update()
                    peer_topic = self.server.devices[peer]["inbox"]
                    self.json(200, archive.update_pair(device, peer, revision, consent, peer_topic))
                    return
            if target.path == "/messages":
                if method == "GET":
                    self.page(target.query, device, peer)
                    return
                if method == "POST" and not target.query:
                    revision = self.pair_revision()
                    message = validate_metadata(self.body(MESSAGE_BYTES, "application/json"), device, peer)
                    text_only = self.headers.get_all("X-PetBox-Text-Only", [])
                    if text_only not in ([], ["1"]) or (text_only and message["audio_id"]):
                        fail(400, "invalid_text_only")
                    topic = self.server.devices[peer]["inbox"]
                    created, state = archive.store(message, topic, revision, text_only=bool(text_only),
                                                   sender_topic=settings["inbox"])
                    self.json(201 if created else 200, {"id": message["id"], "state": state})
                    return

            match = MESSAGE_PATH.fullmatch(target.path)
            if not match or target.query:
                fail(404, "not_found")
            message_id, action = match.groups()
            if method == "PUT" and action == "audio":
                revision = self.pair_revision()
                created = archive.stage_audio(message_id, device, peer, self.body(WAV_BYTES, "audio/wav"), revision)
                self.json(201 if created else 200, {"id": message_id, "state": "audio_saved"})
            elif method == "GET" and action == "audio":
                self.audio(archive.download(message_id, device, peer))
            elif method == "POST" and action == "received":
                if self.headers.get("Transfer-Encoding") or self.headers.get_all("Content-Length", ["0"]) != ["0"]:
                    fail(400, "unexpected_body")
                archive.received(message_id, device, peer)
                self.json(200, {"id": message_id, "state": "device_saved"})
            elif method == "GET" and not action:
                self.json(200, archive.state(message_id, device, peer))
            else:
                fail(404, "not_found")
        except RequestError as error:
            self.json(error.status, error.body if error.body is not None else {"error": str(error)})
        except (TimeoutError, BrokenPipeError, ConnectionResetError):
            return
        except (OSError, sqlite3.Error):
            logging.warning("Операция с архивом завершилась ошибкой")
            self.json(503, {"error": "archive_unavailable"})

    def do_GET(self):
        self.dispatch("GET")

    def do_PUT(self):
        self.dispatch("PUT")

    def do_POST(self):
        self.dispatch("POST")


class TlsServer(ThreadingHTTPServer):
    def get_request(self):
        source, address = super().get_request()
        try:
            source.settimeout(10)
            return self.tls.wrap_socket(source, server_side=True), address
        except OSError:
            source.close()
            raise


def validate_devices(devices):
    topics = set()
    for device, settings in devices.items():
        token, peer, topic = (settings[field] for field in ("token", "peer", "inbox"))
        if (not valid_id(device) or not valid_id(peer) or peer == device or peer not in devices
                or devices[peer]["peer"] != device or not isinstance(token, str) or not token
                or not isinstance(topic, str) or not 0 < len(topic.encode("utf-8")) < 96
                or re.search(r"[\x00-\x20\x7f#+]", topic) or topic in topics):
            raise ValueError("Неверная регистрация пары")
        topics.add(topic)
    if not topics:
        raise ValueError("Нет зарегистрированных пар")


def audio_command(config, name, directory):
    command = config.get(name)
    if command is None:
        return None
    if (not isinstance(command, list) or not command or not command[0] or
            any(not isinstance(argument, str) or "\0" in argument for argument in command)):
        raise ValueError(f"Неверная команда {name}")
    binary = Path(command[0])
    if binary.parent != Path(".") or command[0].startswith(("./", ".\\")):
        command = [str(directory / binary), *command[1:]]
    return command


def main(path):
    path = Path(path).resolve()
    config = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    validate_devices(config["devices"])
    listen = config["listen"]
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(path.parent / listen["cert"], path.parent / listen["key"])
    tts_command = audio_command(config, "tts_command", path.parent)
    stt_command = audio_command(config, "stt_command", path.parent)
    consent_required = config.get("consent_required", True)
    if type(consent_required) is not bool:
        raise ValueError("Неверный режим согласия пары")
    archive = Archive(path.parent / config["data_dir"], tts_command, consent_required, stt_command)
    mqtt = config["mqtt"]
    if mqtt.get("library") and Path(mqtt["library"]).parent != Path("."):
        mqtt["library"] = str(path.parent / mqtt["library"])
    publisher = Mosquitto(mqtt, path.parent / mqtt["ca"])
    stopped = threading.Event()
    delivery = threading.Thread(target=archive.publish_pending, args=(publisher.publish, stopped), daemon=True)
    try:
        with BoundedHttpServer((listen.get("host", "127.0.0.1"), int(listen.get("port", 9443))), Handler) as server:
            # Рукопожатие начинается при чтении в обработчике, после получения места.
            server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
            server.devices = config["devices"]
            server.archive = archive
            delivery.start()
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
    finally:
        stopped.set()
        if delivery.is_alive():
            delivery.join()
        publisher.close()


def cli():
    if len(sys.argv) != 2:
        raise SystemExit("Использование: python message_server.py <конфигурация.json>")

    def stop(_signal, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    if os.name == "nt":
        signal.signal(signal.SIGBREAK, stop)
    try:
        main(sys.argv[1])
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cli()
