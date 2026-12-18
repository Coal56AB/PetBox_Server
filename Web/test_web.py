"""Проверки общего браузерного API, ролей и существующего обмена настройками."""
import http.client
import json
import os
from pathlib import Path
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from main import Handler, Limits, BoundedHttpServer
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
            headers.update({"Origin": origin, "X-PetBox-Request": "1", "Content-Type": "application/json"})
            if csrf and self.csrf:
                headers["X-CSRF-Token"] = self.csrf
            body = json.dumps(body).encode()
        try:
            connection.request("POST" if body is not None else "GET", "/web/api" + endpoint, body, headers)
            response = connection.getresponse()
            result = json.loads(response.read())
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
