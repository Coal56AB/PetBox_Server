"""HTTPS-терминатор размещён на Nginx, приложение принимает только loopback."""
import argparse
from collections import defaultdict, deque
import getpass
import hmac
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import re
import sys
import threading
import time
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ESP32" / "tools"))
from remote_settings import Accounts, RequestError, fail, json_object, validate_origin
from remote_firmware import FirmwareError, MAX_IMAGE
from https_server import BoundedHttpServer
from store import PortalStore, SESSION_SECONDS
from services import Services, ServiceError, read_json
from weather import search_places


ROOT = Path(__file__).resolve().parent
SESSION_COOKIE_NAME = "__Host-petbox-web"
API = "/web/api"
ASSETS = {"/": ("index.html", "text/html"), "/settings": ("index.html", "text/html"),
          "/web/favicon.svg": ("favicon.svg", "image/svg+xml"),
          "/web/app.js": ("app.js", "text/javascript"), "/web/style.css": ("style.css", "text/css"),
          "/web/voice.js": ("voice.js", "text/javascript"), "/web/voice-capture.js": ("voice-capture.js", "text/javascript")}
MAX_BODY = 8192
MAX_VOICE_BODY = 650_000


class Limits:
    def __init__(self):
        self.lock = threading.Lock()
        self.attempts = defaultdict(deque)

    def check(self, key, max_attempts, interval):
        now = time.monotonic()
        with self.lock:
            # Граница памяти при большом потоке входящих адресов.
            if len(self.attempts) >= 4096:
                self.attempts = defaultdict(deque, {k: v for k, v in self.attempts.items() if v and v[-1] > now - 900})
                if len(self.attempts) >= 4096 and key not in self.attempts:
                    fail(429, "rate_limit")
            events = self.attempts[key]
            while events and events[0] <= now - interval:
                events.popleft()
            if len(events) >= max_attempts:
                fail(429, "rate_limit")
            events.append(now)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass

    def send_data(self, status, data, kind="application/json", token=None):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", kind + ("; charset=utf-8" if kind != "audio/wav" else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                         "media-src 'self'; connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
        if token is not None:
            age = SESSION_SECONDS if token else 0
            self.send_header("Set-Cookie", f"{SESSION_COOKIE_NAME}={token}; Path=/; Max-Age={age}; Secure; HttpOnly; SameSite=Strict")
        self.end_headers()
        if data:
            self.wfile.write(data)

    def token(self):
        try:
            values = self.headers.get_all("Cookie", [])
            if len(values) != 1:
                return None
            cookie = SimpleCookie(values[0]).get(SESSION_COOKIE_NAME)
            return cookie.value if cookie else None
        except CookieError:
            return None

    def browser_post(self, session=None):
        if self.headers.get_all("Origin", []) != [self.server.origin]:
            fail(403, "bad_origin")
        if self.headers.get_all("X-PetBox-Request", []) != ["1"]:
            fail(403, "csrf")
        if session:
            csrf = self.headers.get_all("X-CSRF-Token", [])
            if len(csrf) != 1 or not hmac.compare_digest(csrf[0], session["csrf"]):
                fail(403, "csrf")

    def body(self, fields, maximum=MAX_BODY):
        sizes = self.headers.get_all("Content-Length", [])
        if (len(sizes) != 1 or not re.fullmatch(r"[0-9]{1,6}", sizes[0]) or
                self.headers.get_all("Transfer-Encoding")):
            fail(400, "bad_length")
        count = int(sizes[0])
        if not 0 < count <= maximum:
            fail(413, "body_size")
        if self.headers.get_content_type() != "application/json" or len(self.headers.get_all("Content-Type", [])) != 1:
            fail(415, "json_required")
        try:
            data = self.rfile.read(count)
            if len(data) != count:
                fail(400, "bad_length")
            value = json.loads(data.decode("utf-8"), object_pairs_hook=json_object)
        except (ValueError, RecursionError):
            fail(400, "bad_json")
        if not isinstance(value, dict) or set(value) != set(fields):
            fail(400, "bad_fields")
        return value

    def firmware_body(self):
        sizes = self.headers.get_all("Content-Length", [])
        if (len(sizes) != 1 or not re.fullmatch(r"[0-9]{1,8}", sizes[0]) or
                self.headers.get_all("Transfer-Encoding")):
            fail(400, "bad_length")
        count = int(sizes[0])
        if not 0 < count <= MAX_IMAGE:
            fail(413, "body_size")
        if (len(self.headers.get_all("Content-Type", [])) != 1 or
                self.headers.get_content_type() != "application/octet-stream"):
            fail(415, "bad_firmware")
        image = self.rfile.read(count)
        if len(image) != count:
            fail(400, "bad_length")
        return image

    def throttle(self, action, maximum, seconds):
        # Nginx заменяет X-Real-IP собственным $remote_addr; прямой listener недоступен извне.
        peer = self.headers.get("X-Real-IP", self.client_address[0])
        self.server.limits.check((action, peer[:80]), maximum, seconds)
        self.server.limits.check((action, "all"), maximum * 10, seconds)

    @staticmethod
    def require_role(session, role):
        if session["role"] != role:
            fail(403, "forbidden")

    def device(self, session, device):
        if device not in self.server.devices:
            fail(404, "device")
        if session["role"] != "admin" and session["device"] != device:
            fail(404, "device")

    def device_view(self, device, bindings=None):
        status = self.server.store.status(device)
        status["label"] = self.server.devices[device].get("label", device)
        status["online"] = bool(status["updated_at"] and time.time() - status["updated_at"] <= 90)
        if bindings is not None:
            status["owner"] = bindings.get(device)
        return status

    def dispatch(self, post):
        path, query_mark, query = self.path.partition("?")
        if not post and not query_mark and path in ASSETS:
            filename, kind = ASSETS[path]
            return self.send_data(200, (ROOT / filename).read_bytes(), kind)
        if not path.startswith(API + "/"):
            fail(404, "not_found")
        route = path[len(API):]
        if query_mark and (post or not re.fullmatch(r"/devices/[A-Za-z0-9_-]{1,36}/messages", route)):
            fail(404, "not_found")
        if post and route in ("/login", "/register"):
            self.browser_post()
            self.throttle("account", 12, 300)
            body = self.body({"login", "password"})
            login = (self.server.store.create_user(**body) if route == "/register"
                     else self.server.store.authenticate(**body))
            self.server.store.session_delete(self.token())
            token = self.server.store.session_create(login)
            return self.send_data(200, self.server.store.session(token), token=token)
        session = self.server.store.session(self.token())
        if not session:
            fail(401, "session_required")
        if post:
            self.browser_post(session)
        store = self.server.store
        if route == "/session" and not post:
            return self.send_data(200, session)
        if route == "/logout" and post:
            self.body(set())
            store.session_delete(self.token())
            return self.send_data(200, {}, token="")
        if route == "/password" and post:
            self.throttle("password", 8, 300)
            body = self.body({"current", "password"})
            if not isinstance(body["current"], str):
                fail(400, "bad_credentials")
            store.replace_password(session["login"], body["password"], body["current"])
            token = store.session_create(session["login"])
            return self.send_data(200, store.session(token), token=token)
        if route == "/pair" and post:
            self.require_role(session, "owner")
            self.throttle("pair", 12, 300)
            code = self.body({"code"})["code"]
            device = store.bind(session["login"], code, self.server.devices)
            return self.send_data(200, {"device": device})
        if route == "/devices" and not post:
            admin = session["role"] == "admin"
            devices = self.server.devices if admin else [session["device"]] if session["device"] in self.server.devices else []
            bindings = store.bindings() if admin else None
            return self.send_data(200, [self.device_view(device, bindings) for device in devices])
        match = re.fullmatch(r"/devices/([A-Za-z0-9_-]{1,36})/(settings|weather-search|interaction|chat|chat-voice|chat-cancel|message|messages|message-audio/([A-Za-z0-9_-]{1,36})|voice|music|music-disconnect|diagnostics|firmware|firmware-cancel|unbind|voice-preset|audio/([1-9][0-9]{0,15}))", route)
        if not match:
            fail(404, "not_found")
        device, action, partner_audio, event = match.groups()
        self.device(session, device)
        if action == "settings":
            if post:
                body = self.body({"setting", "value"})
                login = session["login"] if session["role"] == "owner" else None
                return self.send_data(202, {"pending": store.change_setting(device, login=login, **body)})
            return self.send_data(200, self.device_view(device))
        if action == "weather-search" and post:
            self.throttle("weather", 20, 60)
            return self.send_data(200, search_places(**self.body({"query", "country"})))
        if action == "interaction" and not post:
            return self.send_data(200, self.server.services.interactions.overview(device, session["login"]))
        if action == "chat-cancel" and post:
            self.throttle("chat-cancel", 30, 60)
            self.body(set())
            return self.send_data(200, self.server.services.interactions.cancel_partner(device, session["login"]))
        if action == "chat" and post:
            self.throttle("chat", 20, 60)
            snapshot = store.status(device)
            profile = snapshot.get("values") or {}
            return self.send_data(200, self.server.services.interactions.chat(device, session["login"],
                self.body({"text"})["text"], name=profile.get("pet_name"), gender=profile.get("pet_gender"),
                temperament=profile.get("temperament", 1), snapshot=snapshot))
        if action == "chat-voice" and post:
            self.throttle("chat-voice", 12, 60)
            snapshot = store.status(device)
            profile = snapshot.get("values") or {}
            audio = self.body({"audio"}, maximum=MAX_VOICE_BODY)["audio"]
            return self.send_data(200, self.server.services.interactions.voice_chat(device, session["login"],
                audio, name=profile.get("pet_name"), gender=profile.get("pet_gender"),
                temperament=profile.get("temperament", 1), snapshot=snapshot))
        if action == "message" and post:
            self.throttle("message", 20, 60)
            return self.send_data(200, self.server.services.interactions.message(device, self.body({"text"})["text"]))
        if action == "messages" and not post:
            try:
                options = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=2) if query else {}
                before, limit = options.get("before", ["0"]), options.get("limit", ["20"])
                if (set(options) - {"before", "limit"} or len(before) != 1 or len(limit) != 1 or
                        not re.fullmatch(r"[0-9]{1,19}", before[0]) or not re.fullmatch(r"[0-9]{1,2}", limit[0]) or
                        not 0 <= int(before[0]) <= (1 << 63) - 1 or not 1 <= int(limit[0]) <= 32):
                    raise ValueError
            except ValueError:
                fail(400, "bad_page")
            return self.send_data(200, self.server.services.interactions.history(device, int(before[0]), int(limit[0])))
        if partner_audio and not post:
            return self.send_data(200, self.server.services.interactions.partner_audio(device, partner_audio), "audio/wav")
        self.require_role(session, "admin")
        if action == "firmware":
            if post:
                self.throttle("firmware", 6, 60)
                store.firmware.queue(device, self.firmware_body())
            return self.send_data(202 if post else 200, store.firmware.view(device))
        if action == "firmware-cancel" and post:
            store.firmware.cancel(device, self.body({"id"})["id"])
            return self.send_data(200, store.firmware.view(device))
        if action == "unbind" and post:
            self.body(set())
            store.unbind(device)
            return self.send_data(200, {})
        services = self.server.services
        if action == "voice" and not post:
            data = services.voice(device)
            data["job"] = store.voice_job(device)
            return self.send_data(200, data)
        if action == "voice-preset" and not post:
            return self.send_data(200, {"job": store.voice_job(device)})
        if action == "voice-preset" and post:
            preset = self.body({"preset"})["preset"]
            options = services.profiles.get(device, {}).get("voice_presets", [])
            if not isinstance(preset, str) or preset not in [item["id"] for item in options]:
                fail(400, "bad_preset")
            return self.send_data(202, {"id": store.queue_voice_job(device, preset)})
        if action == "music" and not post:
            return self.send_data(200, services.music(device))
        if action == "music-disconnect" and post:
            provider = self.body({"provider"})["provider"]
            if provider not in ("yandex", "vk"):
                fail(400, "bad_provider")
            try:
                return self.send_data(200, services.disconnect_music(device, provider))
            except ServiceError:
                fail(503, "unavailable")
        if action == "diagnostics" and not post:
            return self.send_data(200, services.diagnostics(device, store.status(device)))
        if event and not post:
            try:
                return self.send_data(200, services.recording(device, event), "audio/wav")
            except ServiceError:
                fail(404, "recording")
        fail(405, "method")

    def handle_api(self, post):
        try:
            self.dispatch(post)
        except (RequestError, FirmwareError) as error:
            self.send_data(error.status, {"error": error.code})
        except (OSError, ValueError, TypeError):
            self.send_data(503, {"error": "unavailable"})

    def do_GET(self):
        self.handle_api(False)

    def do_POST(self):
        self.handle_api(True)


def configuration(path):
    path = path.resolve()
    config = read_json(path)
    if "settings_config" in config:
        settings_path = (path.parent / config["settings_config"]).resolve()
        settings = read_json(settings_path)
        origin = validate_origin(config.get("origin", settings["origin"]))
        if origin != settings["origin"]:
            raise ValueError("Origin портала должен совпадать с удалёнными настройками")
        devices = settings["devices"]
        Accounts({}, devices)
        directory = settings_path.parent / settings["data_dir"]
    else:
        origin = validate_origin(config["origin"])
        devices = config["devices"]
        if not isinstance(devices, list) or not devices or len(set(devices)) != len(devices) or any(
                not isinstance(device, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", device) for device in devices):
            raise ValueError("Ожидается список идентификаторов устройств")
        directory = path.parent / config["data_dir"]
    # В обработчики попадают только имена устройств, без токенов.
    profiles = config.get("profiles", {})
    labels = {key: {"label": profiles.get(key, {}).get("label", key)} for key in devices}
    if set(profiles) - set(devices):
        raise ValueError("Неизвестный профиль устройства")
    store = PortalStore(directory)
    if config.get("settings_notify"):
        from notifications import SettingsNotifier
        notifier = SettingsNotifier(config["settings_notify"], path.parent)
        if set(notifier.topics) != set(devices):
            raise ValueError("Темы MQTT должны соответствовать устройствам портала")
        store.notify_settings = notifier.notify
    return config, origin, labels, store, Services(path.parent, profiles)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--create-admin", metavar="LOGIN")
    parser.add_argument("--reset-password", metavar="LOGIN")
    args = parser.parse_args()
    config, origin, devices, store, services = configuration(args.config)
    if args.create_admin or args.reset_password:
        if args.create_admin and args.reset_password:
            parser.error("Выберите одно действие")
        password = getpass.getpass("Новый пароль: ")
        if password != getpass.getpass("Повтор пароля: "):
            raise SystemExit("Пароли должны совпадать")
        if args.create_admin:
            store.create_user(args.create_admin, password, "admin")
        else:
            store.replace_password(args.reset_password, password)
        return
    with BoundedHttpServer(("127.0.0.1", int(config.get("port", 9462))), Handler) as server:
        server.origin, server.devices, server.store, server.services = origin, devices, store, services
        server.limits = Limits()
        server.serve_forever()


if __name__ == "__main__":
    main()
