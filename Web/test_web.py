"""Проверки общего браузерного API, ролей и существующего обмена настройками."""
import http.client
import base64
import hashlib
import json
import os
from pathlib import Path
import struct
import tempfile
from threading import Thread
import time
import unittest
import zlib
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from main import Handler, Limits, BoundedHttpServer
from remote_settings import Handler as DeviceHandler, Accounts, SettingsStore
from remote_firmware import FirmwareError, SECTOR, SIGNATURE_BLOCK
from services import Services
from store import PortalStore
from voice_profiles import apply_preset
from weather import search_places


ORIGIN = "https://petbox.test"
OWNER_PASSWORD = "test-fixture-owner-password"
ADMIN_PASSWORD = "test-fixture-admin-password"
WRONG_PASSWORD = "test-fixture-wrong-password"
NEW_PASSWORD = "test-fixture-new-password"
RESET_PASSWORD = "test-fixture-reset-password"
VALUES = {"brightness": 70, "volume": 50, "sensitivity": 75, "sleep": 10,
          "sounds": 1, "dnd": 0, "temperament": 1, "pet_name": "Луна"}


def firmware_fixture(variant=b"petbox", version=b"0.1.1"):
    """Минимальный заголовок и блок целостности; подпись проверяет ESP-IDF на устройстве."""
    app = bytearray(SECTOR)
    app[0] = 0xe9
    app[12:14] = b"\x09\x00"
    app[32:36] = b"\x32\x54\xcd\xab"
    app[48:48 + len(version)] = version
    app[80:80 + len(variant)] = variant
    app[112:120] = b"12:34:56"
    app[128:139] = b"Dec 20 2026"
    app[176:180] = b"\x12\x34\x56\x78"
    signature = bytearray(SIGNATURE_BLOCK)
    signature[:2] = b"\xe7\x02"
    signature[4:36] = hashlib.sha256(app).digest()
    struct.pack_into("<I", signature, 1196, zlib.crc32(signature[:1196]))
    return bytes(app + signature + b"\xff" * (SECTOR - SIGNATURE_BLOCK))


class Browser:
    def __init__(self, port):
        self.port = port
        self.cookie = ""
        self.csrf = ""

    def call(self, endpoint, body=None, *, origin=ORIGIN, csrf=True):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        if self.cookie:
            headers["Cookie"] = self.cookie
        if body is not None:
            kind = "application/octet-stream" if isinstance(body, bytes) else "application/json"
            headers.update({"Origin": origin, "X-PetBox-Request": "1", "Content-Type": kind})
            if csrf and self.csrf:
                headers["X-CSRF-Token"] = self.csrf
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
        try:
            connection.request("POST" if body is not None else "GET", "/web/api" + endpoint, body, headers)
            response = connection.getresponse()
            payload = response.read()
            result = payload if response.getheader("Content-Type") == "audio/wav" else json.loads(payload)
            if response.getheader("Set-Cookie"):
                cookie = response.getheader("Set-Cookie")
                assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=Strict" in cookie
                self.cookie = cookie.split(";", 1)[0]
            if result.get("csrf") if isinstance(result, dict) else False:
                self.csrf = result["csrf"]
            return response.status, result
        finally:
            connection.close()


class WebTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = PortalStore(Path(self.temp.name))
        self.store.create_user("admin", ADMIN_PASSWORD, "admin")
        self.store.publish("luna", VALUES, None, False)
        self.store.publish("musya", dict(VALUES, pet_name="Муся"), None, False)
        self.store.register_pair("luna", "ABCD-EFGH-JKMN")
        self.store.register_pair("musya", "PQRS-TVWX-YZ01")
        self.server = BoundedHttpServer(("127.0.0.1", 0), Handler)
        self.server.origin = ORIGIN
        self.server.store = self.store
        self.server.devices = {"luna": {"label": "Луна"}, "musya": {"label": "Муся"}}
        self.server.services = Services(Path(self.temp.name), {"luna": {"voice_presets": [{"id":"local","label":"Локальный"}]}})
        self.server.limits = Limits()
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.owner = Browser(self.server.server_port)
        self.admin = Browser(self.server.server_port)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def register(self, browser, login):
        self.assertEqual(browser.call("/register", {"login":login,"password":OWNER_PASSWORD})[0], 200)

    def test_public_favicon(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            for path in ("/", "/settings"):
                connection.request("GET", path)
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertIn(b'<link rel="icon" type="image/svg+xml" href="/web/favicon.svg">', response.read())
            connection.request("GET", "/web/favicon.svg")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "image/svg+xml; charset=utf-8")
            self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
            self.assertIn("img-src 'self'", response.getheader("Content-Security-Policy"))
            self.assertEqual(response.read(), Path(__file__).with_name("favicon.svg").read_bytes())
        finally:
            connection.close()

    def test_owner_binding_and_access(self):
        self.assertEqual(self.owner.call("/devices")[0], 401)
        self.register(self.owner, "owner1")
        self.assertEqual(self.owner.call("/devices"), (200, []))
        self.assertEqual(self.owner.call("/pair", {"code":"ABCD-EFGH-JKMN"}, csrf=False)[0],403)
        self.assertEqual(self.owner.call("/pair", {"code":"ABCD-EFGH-JKMN"}, origin="https://evil.test")[0],403)
        self.assertEqual(self.owner.call("/pair", {"code":"ABCD-EFGH-JKMN"}), (200, {"device":"luna"}))
        self.assertEqual([item["device_id"] for item in self.owner.call("/devices")[1]], ["luna"])
        self.assertEqual(self.owner.call("/devices/musya/settings")[0], 404)
        self.assertEqual(self.owner.call("/devices/luna/voice")[0], 403)
        self.assertEqual(self.owner.call("/devices/luna/audio/1")[0], 403)
        other = Browser(self.server.server_port)
        self.register(other, "owner2")
        self.assertEqual(other.call("/pair", {"code":"ABCD-EFGH-JKMN"})[0], 404)
        self.store.register_pair("luna", "0123-4567-89AB")
        self.assertEqual(other.call("/pair", {"code":"0123-4567-89AB"})[0], 409)
        self.assertEqual(self.owner.call("/pair", {"code":"PQRS-TVWX-YZ01"})[0], 409)

    def test_pair_confirmation_is_shared_with_device_store(self):
        code = "ABCD-EFGH-JKMN"
        digest = hashlib.sha256(code.encode("ascii")).hexdigest()
        device_store = SettingsStore(Path(self.temp.name))
        self.assertFalse(device_store.pair_status("luna", digest))
        self.register(self.owner, "owner1")
        self.assertEqual(self.owner.call("/pair", {"code":code}), (200, {"device":"luna"}))
        self.assertTrue(device_store.pair_status("luna", digest))
        self.assertFalse(device_store.pair_status("musya", digest))
        self.store.unbind("luna")
        self.assertFalse(device_store.pair_status("luna", digest))

    def test_settings_and_admin(self):
        self.register(self.owner, "owner")
        self.owner.call("/pair", {"code":"ABCD-EFGH-JKMN"})
        self.assertEqual(self.owner.call("/devices/luna/settings", {"setting":"volume","value":70}, csrf=False)[0],403)
        status,pending = self.owner.call("/devices/luna/settings", {"setting":"volume","value":70})
        self.assertEqual(status,202)
        self.assertEqual(self.store.next("luna")["pending"],pending["pending"])
        self.store.publish("luna",dict(VALUES,volume=70),pending["pending"]["id"],True)
        self.assertEqual(self.owner.call("/devices/luna/settings")[1]["values"]["volume"],70)
        self.assertEqual(self.admin.call("/login", {"login":"admin","password":ADMIN_PASSWORD})[0],200)
        self.assertEqual(len(self.admin.call("/devices")[1]),2)
        self.assertEqual(self.admin.call("/devices/luna/voice")[0],200)
        self.assertEqual(self.admin.call("/devices/luna/voice-preset",{"preset":"arbitrary"})[0],400)
        self.assertEqual(self.admin.call("/devices/luna/voice-preset",{"preset":"local"})[0],202)
        self.assertEqual(self.admin.call("/devices/luna/voice-preset",{"preset":"local"})[0],409)
        self.assertEqual(self.admin.call("/devices/luna/unbind",{})[0],200)
        self.assertEqual(self.owner.call("/devices"),(200,[]))
        self.assertEqual(self.owner.call("/devices/luna/settings")[0],404)
        self.assertEqual(self.admin.call("/logout",{})[0],200)
        self.assertEqual(self.admin.call("/devices")[0],401)

    def test_interaction_device_access(self):
        interactions = self.server.services.interactions
        interactions.overview = lambda device, login: {"device":device,"login":login}
        interactions.chat = lambda device, login, text, name=None, gender=None, **options: {"answer":text,"device":device,"name":name}
        interactions.voice_chat = lambda device, login, audio, name=None, gender=None, **options: {"question":"voice","answer":str(len(audio)),"audio":None}
        interactions.message = lambda device, text: {"id":"example","device":device}
        interactions.cancel_partner = lambda device, login: {"cancelled":True}
        interactions.history = lambda device, before, limit: {"messages":[{"id":"test","outgoing":True}],"previous_cursor":None}
        interactions.partner_audio = lambda device, identifier: b"test-wav"
        self.register(self.owner, "owner")
        self.owner.call("/pair", {"code":"ABCD-EFGH-JKMN"})
        self.assertEqual(self.owner.call("/devices/luna/interaction"),(200,{"device":"luna","login":"owner"}))
        self.assertEqual(self.owner.call("/devices/luna/chat",{"text":"hello"},csrf=False)[0],403)
        self.assertEqual(self.owner.call("/devices/luna/chat",{"text":"hello"})[1]["answer"],"hello")
        self.assertEqual(self.owner.call("/devices/luna/chat-voice",{"audio":"A"*200_000},csrf=False)[0],403)
        self.assertEqual(self.owner.call("/devices/luna/chat-voice",{"audio":"A"*200_000})[1]["answer"],"200000")
        self.assertEqual(self.owner.call("/devices/luna/chat-voice",{"audio":"A"*650_001})[0],413)
        self.assertEqual(self.owner.call("/devices/luna/message",{"text":"hello"})[0],200)
        self.assertEqual(self.owner.call("/devices/luna/chat-cancel",{},csrf=False)[0],403)
        self.assertEqual(self.owner.call("/devices/luna/chat-cancel",{}),(200,{"cancelled":True}))
        self.assertEqual(self.owner.call("/devices/luna/messages?before=15&limit=1")[0],200)
        self.assertEqual(self.owner.call("/devices/luna/messages?before=bad")[0],400)
        self.assertEqual(self.owner.call("/devices/luna/message-audio/test"),(200,b"test-wav"))
        self.assertEqual(self.owner.call("/devices/musya/interaction")[0],404)
        self.assertEqual(self.owner.call("/devices/musya/chat",{"text":"hello"})[0],404)
        self.assertEqual(self.owner.call("/devices/musya/chat-voice",{"audio":"hello"})[0],404)
        self.assertEqual(self.owner.call("/devices/musya/message",{"text":"hello"})[0],404)
        self.assertEqual(self.owner.call("/devices/musya/messages")[0],404)
        self.assertEqual(self.owner.call("/devices/musya/chat-cancel",{})[0],404)
        self.assertEqual(self.owner.call("/devices/musya/message-audio/test")[0],404)
        self.admin.call("/login", {"login":"admin","password":ADMIN_PASSWORD})
        self.assertEqual(self.admin.call("/devices/musya/interaction"),(200,{"device":"musya","login":"admin"}))

    def test_expired_pair_and_invalid_password(self):
        self.register(self.owner,"owner")
        with self.store.database(write=True) as db:
            db.execute("UPDATE pairing SET expires_at=?", (int(time.time())-1,))
        self.assertEqual(self.owner.call("/pair", {"code":"ABCD-EFGH-JKMN"})[0],404)
        self.assertEqual(self.admin.call("/login", {"login":"admin","password":WRONG_PASSWORD})[0],401)
        with self.store.database() as db:
            hashes=[row[0] for row in db.execute("SELECT password_hash FROM web_users")]
        self.assertTrue(all(value.startswith("pbkdf2_sha256$600000$") for value in hashes))

    def test_disconnect_music_profile(self):
        requests = []

        class MusicMock(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers["Authorization"], body))
                data = b'{"state":"disconnected"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args):
                pass

        mock = ThreadingHTTPServer(("127.0.0.1", 0), MusicMock)
        thread = Thread(target=mock.serve_forever, daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{mock.server_port}"
        self.server.services = Services(Path(self.temp.name), {
            "luna": {"music_origin": origin, "music_token_env": "WEB_TEST_FIRST"},
            "musya": {"music_origin": origin, "music_token_env": "WEB_TEST_SECOND"}})
        os.environ["WEB_TEST_FIRST"] = "first"
        os.environ["WEB_TEST_SECOND"] = "second"
        try:
            self.register(self.owner, "owner")
            self.owner.call("/pair", {"code":"ABCD-EFGH-JKMN"})
            self.assertEqual(self.owner.call("/devices/luna/music-disconnect", {"provider":"yandex"})[0],403)
            self.admin.call("/login", {"login":"admin","password":ADMIN_PASSWORD})
            self.assertEqual(self.admin.call("/devices/musya/music-disconnect", {"provider":"vk"}, csrf=False)[0],403)
            self.assertEqual(self.admin.call("/devices/musya/music-disconnect", {"provider":"arbitrary"})[0],400)
            self.assertEqual(self.admin.call("/devices/musya/music-disconnect", {"provider":"vk"})[0],200)
            self.assertEqual(requests, [("/device/disconnect", "Basic cGV0Ym94OnNlY29uZA==", {"provider":"vk"})])
        finally:
            mock.shutdown()
            mock.server_close()
            thread.join()
            del os.environ["WEB_TEST_FIRST"]
            del os.environ["WEB_TEST_SECOND"]

    def test_remote_firmware_cancel(self):
        route = "/devices/luna/firmware"
        cancel = "/devices/luna/firmware-cancel"
        image = firmware_fixture()
        self.assertEqual(self.admin.call(cancel, {"id": 1})[0], 401)
        self.register(self.owner, "owner")
        self.owner.call("/pair", {"code": "ABCD-EFGH-JKMN"})
        self.admin.call("/login", {"login": "admin", "password": ADMIN_PASSWORD})
        status, state = self.admin.call(route, image)
        self.assertEqual(status, 202)
        self.assertIsNone(state["current"])
        job = state["job"]
        id = job["id"]
        capability = self.store.firmware.next("luna", ORIGIN)["url"].rsplit("/", 1)[1]
        self.store.firmware.queue("musya", image)
        other = self.store.firmware.view("musya")

        self.assertEqual(self.owner.call(cancel, {"id": id})[0], 403)
        self.assertEqual(self.admin.call(cancel, {"id": id}, csrf=False)[0], 403)
        self.assertEqual(self.admin.call(cancel, {"id": id}, origin="https://evil.test")[0], 403)
        self.assertEqual(self.admin.call(cancel)[0], 405)
        self.assertEqual(self.admin.call(cancel, {"id": True}), (400, {"error": "bad_firmware_job"}))
        conflict = (409, {"error": "firmware_cancel_unavailable"})
        self.assertEqual(self.admin.call(cancel, {"id": id + 1}), conflict)
        self.assertEqual(self.admin.call("/devices/musya/firmware-cancel", {"id": id}), conflict)

        status, canceled = self.admin.call(cancel, {"id": id})
        self.assertEqual(status, 200)
        self.assertEqual(canceled["job"], dict(job, status="canceled"))
        self.assertEqual(self.admin.call(route), (200, canceled))
        self.assertEqual(self.store.firmware.view("musya"), other)
        self.assertEqual(self.store.firmware.next("luna", ORIGIN), {"id": 0})
        with self.store.database() as db:
            self.assertIsNone(db.execute("SELECT image FROM firmware_jobs WHERE id=?", (id,)).fetchone()["image"])
        with self.assertRaises(FirmwareError) as error:
            self.store.firmware.image(capability)
        self.assertEqual(error.exception.status, 404)
        self.assertEqual(self.admin.call(cancel, {"id": id}), conflict)

        report = {"id": id, "status": "downloading", "progress": 10, "version": "old",
                  "failure": "", "variant": "petbox"}
        self.store.firmware.report("luna", **report)
        self.store.firmware.report("luna", **dict(report, status="installed", progress=100))
        self.assertEqual(self.admin.call(route), (200, canceled))
        with self.assertRaises(FirmwareError) as error:
            self.store.firmware.report("luna", **dict(report, status="canceled"))
        self.assertEqual(error.exception.status, 400)

        status, replacement = self.admin.call(route, image)
        self.assertEqual(status, 202)
        replacement_id = replacement["job"]["id"]
        self.assertNotEqual(replacement_id, id)
        self.store.firmware.report("luna", **report)
        self.assertEqual(self.admin.call(route), (200, replacement))
        capability = self.store.firmware.next("luna", ORIGIN)["url"].rsplit("/", 1)[1]
        self.assertEqual(self.store.firmware.image(capability), image)
        claimed = self.admin.call(route)[1]
        self.assertEqual(claimed["job"]["status"], "downloading")
        self.assertEqual(claimed["job"]["progress"], 0)
        self.assertEqual(self.admin.call(cancel, {"id": replacement_id}), conflict)
        self.store.firmware.report("luna", **dict(report, id=replacement_id, status="waiting", progress=0))
        self.assertEqual(self.admin.call(route), (200, claimed))
        self.store.firmware.report("luna", **dict(report, id=replacement_id))
        self.assertEqual(self.admin.call(route)[1]["job"]["progress"], 10)
        self.assertEqual(self.store.firmware.view("musya"), other)

    def test_installed_ota_report_after_usb_update(self):
        firmware = self.store.firmware
        image = firmware_fixture()
        firmware.queue("luna", image)
        job = firmware.view("luna")["job"]
        report = {"id": job["id"], "status": "installed", "progress": 100,
                  "version": job["version"], "failure": "", "variant": "petbox"}
        firmware.report("luna", **report)
        installed = firmware.view("luna")
        self.assertEqual(installed["job"]["status"], "installed")
        self.assertEqual(installed["job"]["progress"], 100)

        usb_version = "0.1.2 (Dec 23 2026 22:24:17, d1610dd5)"
        firmware.report("luna", **dict(report, version=usb_version))
        after_usb = firmware.view("luna")
        self.assertEqual(after_usb["current"]["version"], usb_version)
        self.assertEqual(after_usb["job"], installed["job"])
        firmware.report("luna", **dict(report, progress=50))
        self.assertEqual(firmware.view("luna"), after_usb)

        firmware.queue("luna", firmware_fixture(version=b"0.1.3"))
        queued = firmware.view("luna")
        self.assertEqual(queued["job"]["status"], "waiting")
        self.assertNotEqual(queued["job"]["id"], installed["job"]["id"])
        firmware.report("luna", **report)
        self.assertEqual(firmware.view("luna"), queued)

    def test_remote_firmware_lifecycle(self):
        device_server = BoundedHttpServer(("127.0.0.1", 0), DeviceHandler)
        device_server.origin = ORIGIN
        device_server.store = SettingsStore(Path(self.temp.name))
        accounts = {"luna": {"token": "synthetic-token"}, "musya": {"token": "another-token"}}
        device_server.accounts = Accounts({}, accounts)
        thread = Thread(target=device_server.serve_forever, daemon=True)
        thread.start()

        def device_call(path="/api/device/firmware", report=None, device="luna", origin=None):
            connection = http.client.HTTPConnection("127.0.0.1", device_server.server_port, timeout=5)
            headers = {}
            if device:
                token = base64.b64encode(f"{device}:{accounts[device]['token']}".encode()).decode()
                headers["Authorization"] = "Basic " + token
            if report is not None:
                headers["Content-Type"] = "application/json"
                report = json.dumps(report).encode()
            if origin:
                headers["Origin"] = origin
            try:
                connection.request("POST" if report is not None else "GET", path, report, headers)
                response = connection.getresponse()
                data = response.read()
                if response.getheader("Content-Type").startswith("application/json"):
                    data = json.loads(data)
                return response.status, data
            finally:
                connection.close()

        try:
            route = "/devices/luna/firmware"
            image = firmware_fixture()
            self.register(self.owner, "owner")
            self.owner.call("/pair", {"code": "ABCD-EFGH-JKMN"})
            self.assertEqual(self.owner.call(route)[0], 403)
            self.assertEqual(self.owner.call(route, image)[0], 403)
            self.admin.call("/login", {"login": "admin", "password": ADMIN_PASSWORD})
            self.assertEqual(self.admin.call(route)[1], {"current": None, "job": None})
            self.assertEqual(device_call(device=None)[0], 401)
            self.assertEqual(device_call(origin=ORIGIN)[0], 403)
            self.assertEqual(device_call()[1], {"id": 0})

            old = "0.1.0 (Dec 19 2026 10:00:00, abcdef12)"
            target = "0.1.1 (Dec 20 2026 12:34:56, 12345678)"
            report = {"id": 0, "status": "waiting", "progress": 0, "version": old,
                      "failure": "", "variant": "petbox"}
            self.assertEqual(device_call(report=report)[0], 200)
            self.assertEqual(self.admin.call(route, image, csrf=False)[0], 403)
            self.assertEqual(self.admin.call(route, b"bad")[0], 400)
            corrupt = bytearray(image)
            corrupt[200] ^= 1
            self.assertEqual(self.admin.call(route, bytes(corrupt))[0], 400)
            self.assertEqual(self.admin.call(route, firmware_fixture(b"petbox_gift"))[0], 400)
            status, state = self.admin.call(route, image)
            self.assertEqual(status, 202)
            self.assertEqual(state["current"]["version"], old)
            self.assertEqual(state["job"]["version"], target)
            self.assertEqual(state["job"]["status"], "waiting")
            job = device_call()[1]
            self.assertGreater(job["id"], 0)
            self.assertEqual(job, device_call()[1])
            self.assertEqual(device_call(device="musya")[1], {"id": 0})
            path = job["url"][len(ORIGIN):]
            self.assertEqual(device_call(path, device=None), (200, image))
            self.assertEqual(device_call(path + "x", device=None)[0], 404)
            self.assertEqual(self.admin.call(route, image)[0], 409)

            report["id"] = job["id"]
            report.update(status="downloading", progress=42)
            self.assertEqual(device_call(report=report)[0], 200)
            self.assertEqual(self.admin.call(route)[1]["job"]["progress"], 42)
            self.assertEqual(device_call(report=dict(report, progress=12))[0], 200)
            self.assertEqual(self.admin.call(route)[1]["job"]["progress"], 42)
            self.assertEqual(device_call(path, device=None), (200, image))
            self.assertEqual(device_call(report=report, device="musya")[0], 200)
            self.assertEqual(self.admin.call("/devices/musya/firmware")[1]["current"], None)
            self.assertEqual(device_call(report=dict(report, status="restarting", progress=100))[0], 200)
            self.assertEqual(device_call()[1], job)
            report.update(status="installed", progress=100, version=target)
            self.assertEqual(device_call(report=report)[0], 200)
            self.assertEqual(device_call(report=report)[0], 200)
            self.assertEqual(device_call()[1], {"id": 0})
            self.assertEqual(device_call(path, device=None)[0], 404)
            self.assertEqual(self.admin.call(route)[1]["current"]["version"], target)

            report.update(status="rollback", version=old, failure="rollback")
            self.assertEqual(device_call(report=report)[0], 200)
            self.assertEqual(self.admin.call(route)[1]["job"]["status"], "rollback")
            self.assertEqual(self.admin.call(route, image)[0], 202)
            second = device_call()[1]
            self.assertNotEqual(second["id"], job["id"])
            self.assertEqual(device_call(report=report)[0], 200)
            state = self.admin.call(route)[1]
            self.assertEqual(state["current"]["version"], old)
            self.assertEqual(state["job"]["id"], second["id"])
            self.assertEqual(state["job"]["status"], "waiting")
            report.update(id=second["id"], status="installed", failure="",
                          version="0.1.1 (Dec 20 2026 12:34:56, 87654321)")
            self.assertEqual(device_call(report=report)[0], 200)
            state = self.admin.call(route)[1]
            self.assertEqual(state["job"]["status"], "failed")
            self.assertEqual(state["job"]["failure"], "version_mismatch")
        finally:
            device_server.shutdown()
            device_server.server_close()
            thread.join()

    def test_password_change_revokes_sessions(self):
        self.register(self.owner, "owner")
        old = Browser(self.server.server_port)
        self.assertEqual(old.call("/login", {"login":"owner","password":OWNER_PASSWORD})[0],200)
        self.assertEqual(self.owner.call("/password", {"current":WRONG_PASSWORD,"password":NEW_PASSWORD})[0],401)
        self.assertEqual(self.owner.call("/password", {"current":OWNER_PASSWORD,"password":NEW_PASSWORD}, csrf=False)[0],403)
        self.assertEqual(self.owner.call("/password", {"current":OWNER_PASSWORD,"password":NEW_PASSWORD})[0],200)
        self.assertEqual(old.call("/session")[0],401)
        self.assertEqual(self.owner.call("/session")[0],200)
        self.assertEqual(old.call("/login", {"login":"owner","password":OWNER_PASSWORD})[0],401)
        self.assertEqual(old.call("/login", {"login":"owner","password":NEW_PASSWORD})[0],200)
        self.store.replace_password("owner", RESET_PASSWORD)
        self.assertEqual(old.call("/session")[0],401)
        self.assertEqual(self.owner.call("/session")[0],401)

    def test_password_minimum_eight_characters(self):
        short = "x" * 7
        initial = "x" * 8
        replacement = "y" * 8
        self.assertEqual(self.owner.call("/register", {"login": "owner", "password": short})[0], 400)
        self.assertEqual(self.owner.call("/register", {"login": "owner", "password": initial})[0], 200)
        self.assertEqual(self.owner.call("/password", {"current": initial, "password": short})[0], 400)
        self.assertEqual(self.owner.call("/password", {"current": initial, "password": replacement})[0], 200)
        self.assertEqual(Browser(self.server.server_port).call("/login", {"login": "owner", "password": replacement})[0], 200)

    def test_weather_search_and_never_sleep(self):
        self.store.publish("luna", dict(VALUES, weather_place=None), None, False)
        self.register(self.owner,"owner")
        self.owner.call("/pair", {"code":"ABCD-EFGH-JKMN"})
        query = {"query":"Москва", "country":"RU"}
        feature = {"geometry":{"type":"Point", "coordinates":[37.62,55.75]},
                   "properties":{"name":"Москва", "countrycode":"ru", "state":"Москва"}}
        route = "/devices/luna/weather-search"
        with patch("weather.fetch_photon", return_value=[feature]) as upstream:
            self.assertEqual(self.owner.call(route, query, csrf=False)[0],403)
            self.assertEqual(self.owner.call("/devices/musya/weather-search", query)[0],404)
            self.assertEqual(self.owner.call(route, {"query":"М", "country":"RU"})[0],400)
            self.assertEqual(self.owner.call(route, {"query":"Москва", "country":"https://evil"})[0],400)
            status, results = self.owner.call(route, query)
            self.assertEqual(status,200)
            self.assertEqual(results, [{"place":{"name":"Москва", "country":"RU", "lat":5575, "lon":3762}, "details":[]}])
            upstream.assert_called_once_with("Москва", "RU")
        self.assertEqual(self.owner.call("/devices/luna/settings", {"setting":"weather_place", "value":results[0]["place"]})[0],202)
        command = self.store.next("luna")["pending"]
        values = dict(VALUES,weather_place=results[0]["place"])
        self.store.publish("luna", values, command["id"], True)
        self.assertEqual(self.owner.call("/devices/luna/settings", {"setting":"sleep", "value":0})[0],202)
        command = self.store.next("luna")["pending"]
        self.store.publish("luna", dict(values,sleep=0), command["id"], True)
        self.assertEqual(self.owner.call("/devices/luna/settings")[1]["values"]["sleep"],0)


class PresetTest(unittest.TestCase):
    def test_vosk_corroboration_removed_for_local_and_restored_for_groq(self):
        source = {"stt_backend":"groq","cloud_stt_fallback":"gigaam","cloud_stt_corroboration":"vosk",
                  "vosk_model":"/srv/petbox/models/vosk-model-small-ru-0.22"}
        local = apply_preset(source,{"stt_backend":"gigaam","cloud_stt_fallback":None})
        self.assertNotIn("cloud_stt_corroboration",local)
        self.assertEqual(local["vosk_model"],source["vosk_model"])
        restored = apply_preset(local,{"stt_backend":"groq","cloud_stt_fallback":"gigaam",
                                       "cloud_stt_corroboration":"vosk"})
        self.assertEqual(restored,source)
        with self.assertRaises(ValueError):
            apply_preset(source,{"cloud_stt_corroboration":"unknown"})

    def test_only_allowed_fields(self):
        source={"stt_backend":"groq","piper":{"rate":1},"llm":[{"provider":"groq","model":"a"},{"provider":"openrouter","model":"b"}]}
        result=apply_preset(source,{"stt_backend":"gigaam","piper_rate":1.1,"llm_order":["openrouter/b","groq/a"]})
        self.assertEqual(result["llm"][0]["provider"],"openrouter")
        self.assertEqual(result["piper"]["rate"],1.1)
        self.assertEqual(source["piper"]["rate"],1)
        for changes in ({"tts_command":["rm"]},{"key_env":"BAD"},{"llm_order":["unknown"]},{"piper_rate":10}):
            with self.assertRaises(ValueError):
                apply_preset(source,changes)


class WeatherTest(unittest.TestCase):
    def test_filters_invalid_features_and_bounds_utf8(self):
        def feature(name, country, coordinates):
            return {"geometry":{"type":"Point", "coordinates":coordinates},
                    "properties":{"name":name, "countrycode":country, "district":"Район", "city":"Район"}}
        valid = feature("Я"*50, "ru", [37.625,55.755])
        valid["properties"]["osm_value"] = "city"
        records = [None, feature("Город", "BY", [1,2]), feature("Город", "RU", [181,0]),
                   feature("Город", "RU", [float("nan"),0]), feature("Город", "RU", [True,0]), valid, valid,
                   feature("\u0000", "RU", [1,2])]
        with patch("weather.fetch_photon", return_value=records):
            places = search_places("Город", "RU")
        self.assertEqual(len(places),1)
        self.assertEqual(places[0]["place"]["name"],"Я"*32)
        self.assertEqual(places[0]["place"]["lat"],5576)
        self.assertEqual(places[0]["details"],["Город","Район"])


if __name__ == "__main__":
    unittest.main()
