"""Аккаунты и привязка устройств общего портала PetBox."""
import hashlib
import hmac
import re
import secrets
from threading import RLock
import time

from remote_settings import PAIR_CODE, PASSWORD_HASH, SettingsStore, make_hash, owner_hash, valid_setting, fail


LOGIN = re.compile(r"[A-Za-z0-9._-]{3,48}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
SESSION_SECONDS = 30 * 24 * 3600


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def valid_password(value):
    return isinstance(value, str) and 8 <= len(value) <= 128 and len(value.encode("utf-8")) <= 512


class PortalStore(SettingsStore):
    def __init__(self, directory):
        super().__init__(directory)
        self.binding_lock = RLock()
        with self.database(write=True) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS web_users(
                    login TEXT PRIMARY KEY, password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('admin','owner')), created_at INTEGER NOT NULL
                )""")
            db.execute("""
                CREATE TABLE IF NOT EXISTS web_bindings(
                    login TEXT PRIMARY KEY, device TEXT NOT NULL UNIQUE,
                    bound_at INTEGER NOT NULL, FOREIGN KEY(login) REFERENCES web_users(login)
                )""")
            db.execute("""
                CREATE TABLE IF NOT EXISTS web_sessions(
                    token_hash TEXT PRIMARY KEY, login TEXT NOT NULL, csrf TEXT NOT NULL,
                    expires_at INTEGER NOT NULL, FOREIGN KEY(login) REFERENCES web_users(login)
                )""")
            db.execute("""
                CREATE TABLE IF NOT EXISTS web_voice_jobs(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT NOT NULL, preset TEXT NOT NULL,
                    requested_at INTEGER NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT ''
                )""")
            db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS web_voice_pending
                ON web_voice_jobs(device) WHERE state IN ('queued','running')""")

    def create_user(self, login, password, role="owner"):
        if not isinstance(login, str) or not LOGIN.fullmatch(login) or not valid_password(password):
            fail(400, "bad_account")
        login = login.lower()
        password_hash = make_hash(password)
        with self.database(write=True) as db:
            if db.execute("SELECT 1 FROM web_users WHERE login=?", (login,)).fetchone():
                fail(409, "account_exists")
            db.execute("INSERT INTO web_users VALUES(?,?,?,?)", (login, password_hash, role, int(time.time())))
        return login

    def authenticate(self, login, password):
        if not isinstance(login, str) or not LOGIN.fullmatch(login) or not valid_password(password):
            fail(401, "bad_credentials")
        login = login.lower()
        with self.database() as db:
            row = db.execute("SELECT password_hash FROM web_users WHERE login=?", (login,)).fetchone()
        match = PASSWORD_HASH.fullmatch(row["password_hash"]) if row else None
        salt, expected = map(bytes.fromhex, match.groups()) if match else (bytes(16), bytes(32))
        if not hmac.compare_digest(owner_hash(password.encode("utf-8"), salt), expected) or not row:
            fail(401, "bad_credentials")
        return login

    def session_create(self, login):
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = int(time.time())
        with self.database(write=True) as db:
            db.execute("DELETE FROM web_sessions WHERE expires_at<=?", (now,))
            db.execute("INSERT INTO web_sessions VALUES(?,?,?,?)", (digest(token), login, csrf, now + SESSION_SECONDS))
        return token

    def session(self, token):
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            return None
        with self.database() as db:
            row = db.execute("""
                SELECT u.login,u.role,s.csrf,b.device FROM web_sessions s
                JOIN web_users u ON u.login=s.login LEFT JOIN web_bindings b ON b.login=u.login
                WHERE s.token_hash=? AND s.expires_at>?""", (digest(token), int(time.time()))).fetchone()
            return dict(row) if row else None

    def session_delete(self, token):
        if isinstance(token, str) and TOKEN.fullmatch(token):
            with self.database(write=True) as db:
                db.execute("DELETE FROM web_sessions WHERE token_hash=?", (digest(token),))

    def replace_password(self, login, password, current=None):
        if not isinstance(login, str) or not LOGIN.fullmatch(login) or not valid_password(password):
            fail(400, "bad_account")
        login = login.lower()
        new_hash = make_hash(password)
        with self.database(write=True) as db:
            row = db.execute("SELECT password_hash FROM web_users WHERE login=?", (login,)).fetchone()
            if not row:
                fail(404, "account_missing")
            if current is not None:
                if not valid_password(current):
                    fail(401, "bad_credentials")
                salt, expected = map(bytes.fromhex, PASSWORD_HASH.fullmatch(row["password_hash"]).groups())
                if not hmac.compare_digest(owner_hash(current.encode("utf-8"), salt), expected):
                    fail(401, "bad_credentials")
            db.execute("UPDATE web_users SET password_hash=? WHERE login=?", (new_hash, login))
            db.execute("DELETE FROM web_sessions WHERE login=?", (login,))

    def bind(self, login, code, devices):
        if not isinstance(code, str) or not PAIR_CODE.fullmatch(code):
            fail(400, "bad_code")
        now = int(time.time())
        with self.binding_lock, self.database(write=True) as db:
            row = db.execute("""
                SELECT device FROM pairing WHERE code_hash=? AND consumed=0 AND expires_at>?
                """, (digest(code), now)).fetchone()
            if not row or row["device"] not in devices:
                fail(404, "pair_code")
            current = db.execute("SELECT device FROM web_bindings WHERE login=?", (login,)).fetchone()
            if current and current["device"] != row["device"]:
                fail(409, "already_bound")
            owner = db.execute("SELECT login FROM web_bindings WHERE device=?", (row["device"],)).fetchone()
            if owner and owner["login"] != login:
                fail(409, "device_owned")
            self.confirm_pair(db, digest(code))
            # Старые анонимные сессии прекращают доступ при переходе устройства к аккаунту.
            db.execute("DELETE FROM browser_sessions WHERE device=?", (row["device"],))
            if not current:
                db.execute("INSERT INTO web_bindings VALUES(?,?,?)", (login, row["device"], now))
            return row["device"]

    def unbind(self, device):
        with self.binding_lock, self.database(write=True) as db:
            db.execute("DELETE FROM web_bindings WHERE device=?", (device,))
            db.execute("DELETE FROM browser_sessions WHERE device=?", (device,))
            db.execute("UPDATE pairing SET consumed=1 WHERE device=?", (device,))
            db.execute("DELETE FROM pairing_confirmations WHERE device=?", (device,))

    def bindings(self):
        with self.database() as db:
            return {row["device"]: row["login"] for row in db.execute("SELECT device,login FROM web_bindings")}

    def change_setting(self, device, setting, value, login=None):
        if not valid_setting(setting, value):
            fail(400, "bad_setting")
        # Отвязка и постановка команды проходят в одном порядке в веб-процессе.
        with self.binding_lock:
            if login is not None:
                with self.database() as db:
                    bound = db.execute("SELECT 1 FROM web_bindings WHERE device=? AND login=?", (device, login)).fetchone()
                    if not bound:
                        fail(404, "device")
            if self.status(device)["values"] is None:
                fail(409, "no_snapshot")
            return self.queue(device, setting, value)

    def voice_job(self, device):
        with self.database() as db:
            row = db.execute("SELECT * FROM web_voice_jobs WHERE device=? ORDER BY id DESC LIMIT 1", (device,)).fetchone()
            return dict(row) if row else None

    def queue_voice_job(self, device, preset):
        with self.database(write=True) as db:
            if db.execute("SELECT 1 FROM web_voice_jobs WHERE device=? AND state IN ('queued','running')",
                          (device,)).fetchone():
                fail(409, "pending")
            cursor = db.execute("""
                INSERT INTO web_voice_jobs(device,preset,requested_at,state) VALUES(?,?,?,'queued')
                """, (device, preset, int(time.time())))
            job = cursor.lastrowid
        # Исполнитель получает событие после фиксации задания. Таймер восстанавливает пропущенное событие.
        try:
            self.path.with_name("web-voice.request").touch()
        except OSError:
            pass
        return job
