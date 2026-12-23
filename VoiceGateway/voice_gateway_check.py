import base64
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPSConnection
import json
from pathlib import Path
import secrets
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from voice_gateway import (
    CONTEXT_HEADER, CONVERSATION_HEADER, NAME_HEADER, REPLY_HEADER, REPLY_PCM_MEDIA, STREAM_MEDIA, VOICE_STATE_HEADER,
    TEMPERAMENT_HEADER, Conversations, RequestError, SpeechHandler, VoiceServer, conversation_memory_scope, model_answer,
    novelty_request, pcm_wav,
)
from voice_history import VoiceHistory
from voice_monitor import VoiceMonitor, technical_trace
from voice_reply import AudioTooLong
from voice_cloud import TranscriptionFallback
from Messages.message_server import Archive, Handler as MessagesHandler, TlsServer
from Messages.partner_client import PartnerClient, PartnerError


class Recognition:
    def __init__(self, recognize):
        self.recognize = recognize
        self.pcm = bytearray()

    def feed(self, pcm):
        self.pcm.extend(pcm)
        return ""

    def finish(self):
        return self.recognize(bytes(self.pcm))


class VoiceGatewayCheck(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        certificate = self.directory / "localhost.pem"
        self.certificate = certificate
        key = self.directory / "localhost-key.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1,DNS:petbox-messages.internal",
             "-out", str(certificate), "-keyout", str(key)],
            capture_output=True, check=True, timeout=15,
        )
        self.server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.server_tls.load_cert_chain(certificate, key)
        self.client_tls = ssl.create_default_context(cafile=str(certificate))

    def start_gateway(self, name, recognize, synthesize, *, memory_path=None, profile=None, partner_client=None,
                      cloud_stream=False):
        server = VoiceServer(("127.0.0.1", 0), SpeechHandler)
        self.addCleanup(server.server_close)
        auth = "Basic " + base64.b64encode(f"petbox:{name * 32}".encode("ascii")).decode("ascii")
        store = VoiceHistory(memory_path or self.directory / f"{name}.sqlite3")
        server.tls = self.server_tls
        server.device_auth = auth.encode("ascii")
        server.partner_client = partner_client
        scope = conversation_memory_scope(self.directory / profile, server.device_auth) if profile else None
        server.conversations = Conversations(store, memory_scope=scope)
        server.music_planner = profile is not None
        server.gigaam = SimpleNamespace(stream=lambda: Recognition(recognize),
                                        recognize_pcm=lambda pcm, **options: recognize(pcm))
        server.recognizer_factory = None
        if cloud_stream:
            server.gigaam = None
            server.cloud_stt = TranscriptionFallback(lambda wav: recognize(wav[44:]), lambda _: "")
            server.cloud_stt_streaming = True
        server.llama_endpoint = None
        server.llama_model = name
        server.piper = SimpleNamespace(synthesize=synthesize)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server.server_port, auth, store

    def speech(self, port, auth, pcm, *, token="new", name=None, catalog=b"", temperament=None):
        headers = {
            "Authorization": auth,
            "Content-Type": STREAM_MEDIA,
            REPLY_HEADER: "pcm16",
            CONVERSATION_HEADER: token,
            VOICE_STATE_HEADER: "full" if name is not None else "same",
        }
        if name is not None:
            headers[NAME_HEADER] = name
        if temperament is not None:
            headers[TEMPERAMENT_HEADER] = str(temperament)
        if catalog:
            headers[CONTEXT_HEADER] = str(len(catalog))
        client = HTTPSConnection("127.0.0.1", port, context=self.client_tls, timeout=5)
        try:
            client.request("POST", "/speech", [catalog, pcm] if catalog else [pcm], headers, encode_chunked=True)
            response = client.getresponse()
            return response.status, response.headers, response.read()
        finally:
            client.close()

    def test_text_chat_history_isolated_and_reused(self):
        port, auth, _ = self.start_gateway("text", lambda _: "", lambda *_: b"", profile="web")

        def request(token, question, authorization=auth):
            client = HTTPSConnection("127.0.0.1", port, context=self.client_tls, timeout=5)
            try:
                client.request("POST", "/text", json.dumps({"conversation": token, "text": question,
                               "name": "Луна", "gender": "female"}),
                               {"Authorization": authorization, "Content-Type": "application/json"})
                response = client.getresponse()
                return response.status, json.loads(response.read())
            finally:
                client.close()

        first, second = "a" * 32, "b" * 32
        self.assertEqual(request(first, None), (200, {"history": []}))
        self.assertEqual(request(first, "Привет", "bad")[0], 401)
        with patch("voice_gateway.generate_answer", return_value="Привет!") as model:
            self.assertEqual(request(first, "Привет"), (200, {"answer": "Привет!"}))
            self.assertEqual(request(first, "Как дела?"), (200, {"answer": "Привет!"}))
            self.assertEqual(model.call_args.args[3], (("Привет", "Привет!"),))
            self.assertNotIn("plan", model.call_args.kwargs)
        self.assertEqual(request(second, None), (200, {"history": []}))
        status, result = request(first, None)
        self.assertEqual(status, 200)
        self.assertEqual(result["history"], [{"question": "Привет", "answer": "Привет!"},
                                             {"question": "Как дела?", "answer": "Привет!"}])

    def test_phone_voice_uses_text_history_and_wav_reply(self):
        pcm = b"\x02\x01" * 16000
        spoken = pcm_wav(pcm)
        port, auth, _ = self.start_gateway("phone", lambda _: "А дальше?", lambda *_: spoken, profile="web")
        token = "c" * 32

        def request(path, key, value, authorization=auth):
            client = HTTPSConnection("127.0.0.1", port, context=self.client_tls, timeout=5)
            try:
                client.request("POST", path, json.dumps({"conversation": token, key: value,
                               "name": "Луна", "gender": "female"}),
                               {"Authorization": authorization, "Content-Type": "application/json"})
                response = client.getresponse()
                return response.status, json.loads(response.read())
            finally:
                client.close()

        def audio_request(wav, authorization=auth):
            return request("/text-voice", "audio", base64.b64encode(wav).decode("ascii"), authorization)

        with patch("voice_gateway.generate_answer", side_effect=["Начало", "Продолжение", "Конец"]) as model:
            self.assertEqual(request("/text", "text", "Расскажи"), (200, {"answer": "Начало"}))
            status, result = audio_request(spoken)
            self.assertEqual(status, 200)
            self.assertEqual((result["question"], result["answer"]), ("А дальше?", "Продолжение"))
            self.assertEqual(base64.b64decode(result["audio"]), spoken)
            self.assertEqual(model.call_args.args[3], (("Расскажи", "Начало"),))
            self.assertEqual(request("/text", "text", "И ещё?"), (200, {"answer": "Конец"}))
            self.assertEqual(model.call_args.args[3], (("Расскажи", "Начало"), ("А дальше?", "Продолжение")))
        self.assertEqual(audio_request(spoken, "bad")[0], 401)
        self.assertEqual(audio_request(pcm_wav(b"\0\0" * 16000)), (422, {"error": "no_speech"}))
        self.assertEqual(audio_request(b"not wav"), (400, {"error": "invalid_wav"}))
        self.assertEqual(audio_request(pcm_wav(b"\x01\x01" * (15 * 16000 + 1))),
                         (413, {"error": "phrase_too_long"}))
        with patch("voice_gateway.recognize_gigaam", return_value=""):
            self.assertEqual(audio_request(spoken), (422, {"error": "no_speech"}))
        with patch("voice_gateway.recognize_gigaam", side_effect=RequestError(504, "stt_timeout")):
            self.assertEqual(audio_request(spoken), (504, {"error": "stt_timeout"}))
        with patch("voice_gateway.generate_answer", return_value="Без звука"), \
                patch.object(SpeechHandler, "synthesize_wav", side_effect=RequestError(503, "tts_failed")):
            self.assertEqual(audio_request(spoken), (200, {"question": "А дальше?", "answer": "Без звука", "audio": None}))
        self.assertEqual(request("/text", "text", None)[1]["history"][-1],
                         {"question": "А дальше?", "answer": "Без звука"})
        with patch("voice_gateway.recognize_gigaam", return_value="слушай"), \
                patch("voice_gateway.generate_answer") as model:
            status, result = audio_request(spoken)
            self.assertEqual((status, result["answer"]), (200, "Слушаю."))
            self.assertFalse(result.get("ended", False))
            model.assert_not_called()
        with patch("voice_gateway.recognize_gigaam", return_value="прикольно ладно пока"), \
                patch("voice_gateway.generate_answer") as model:
            status, result = audio_request(spoken)
            self.assertEqual((status, result["answer"], result["ended"]), (200, "Пока!", True))
            self.assertEqual(base64.b64decode(result["audio"]), spoken)
            model.assert_not_called()

    def test_temperament_shared_web_and_physical(self):
        pcm = b"\x05\x01" * 160
        port, auth, _ = self.start_gateway("style", lambda _: "Как я тебе?", lambda *_: pcm_wav(pcm))
        prompts = []

        def complete(endpoint, prompt, **options):
            prompts.append(prompt)
            return json.dumps({"choices": [{"message": {"content": "Мне интересно с тобой."}}]}).encode()

        with patch("voice_gateway.local_completion", side_effect=complete):
            first = self.speech(port, auth, pcm, name="Luna", temperament=2)
            token = self.assert_reply(first, "Мне интересно с тобой.", pcm)
            self.assertEqual(self.speech(port, auth, pcm, token=token)[0], 200)
            self.assertEqual(self.speech(port, auth, pcm, name="Luna", temperament=0)[0], 200)
            self.assertEqual(self.speech(port, auth, pcm, name="Luna", temperament=3)[0], 400)
            for value in (0, 1, 2):
                client = HTTPSConnection("127.0.0.1", port, context=self.client_tls, timeout=5)
                try:
                    body = {"conversation": "a" * 32, "text": "Расскажи о себе", "name": "Луна",
                            "gender": "female", "temperament": value}
                    client.request("POST", "/text", json.dumps(body),
                                   {"Authorization": auth, "Content-Type": "application/json"})
                    response = client.getresponse()
                    self.assertEqual(response.status, 200, response.read())
                finally:
                    client.close()
            self.assertEqual([prompt["max_tokens"] for prompt in prompts], [400, 400, 96, 96, 256, 400])
            self.assertIn("Характер питомца — сухой", prompts[2]["messages"][0]["content"])
            self.assertIn("Характер питомца — обычный", prompts[4]["messages"][0]["content"])
            self.assertIn("Характер питомца — живой", prompts[5]["messages"][0]["content"])
            model_answer(None, "style", "Расскажи подробно", temperament=0)
            self.assertGreaterEqual(prompts[-1]["max_tokens"], 256)
            model_answer(None, "style", "Ответь кратко", temperament=2)
            self.assertEqual(prompts[-1]["max_tokens"], 96)

    def test_model_persona_preserved_in_reply_and_confirmation(self):
        response = json.dumps({"choices": [{"message": {"content": "Понял."}}]}).encode()
        with patch("voice_gateway.local_completion", return_value=response) as complete:
            for gender, role, example in (("male", "питомец-мальчик", "я рад»"),
                                          ("female", "питомец-девочка", "я рада»")):
                for confirmation in (False, True):
                    with self.subTest(gender=gender, confirmation=confirmation):
                        model_answer(None, "style", "Привет", gender=gender, action_confirmation=confirmation)
                        prompt = complete.call_args.args[1]["messages"][0]["content"]
                        self.assertIn(role, prompt)
                        self.assertIn(example, prompt)
                        self.assertIn("в цитатах и речи о других людях", prompt)

    def test_trace_id_is_retained_only_in_valid_form(self):
        monitor = VoiceMonitor(("127.0.0.1", 8443), "test", "test", None)
        valid = "0123456789abcdef" * 2 + "00000001"
        event = monitor.begin("local", valid)
        self.assertEqual(technical_trace(event)["trace_id"], valid)
        for invalid in ("", None, valid.upper(), valid + "0", valid + "\n", "secret"):
            self.assertNotIn("trace_id", monitor.begin("local", invalid))
            self.assertNotIn("trace_id", technical_trace({"trace_id": invalid}))

    def test_length_finish_removes_only_unfinished_tail(self):
        examples = (
            ("Готовая мысль. Незавершённое продолжение и", "length", "Готовая мысль."),
            ("Первая мысль. Вторая тоже закончена.", "length", "Первая мысль. Вторая тоже закончена."),
            ("Короткий ответ без точки", "length", "Короткий ответ без точки"),
            ("Первая мысль. И ещё без точки", "stop", "Первая мысль. И ещё без точки"),
            ("Она сказала: «Да!» Потом и", "length", "Она сказала: Да!"),
        )
        for raw, reason, expected in examples:
            with self.subTest(raw=raw, reason=reason):
                result = json.dumps({"choices":[{"message":{"content":raw},"finish_reason":reason}]}).encode()
                trace = {}
                with patch("voice_gateway.local_completion", return_value=result):
                    self.assertEqual(model_answer(None,"style","Почему?",trace=trace), expected)
                self.assertEqual(trace["model_raw"], raw)
                self.assertEqual(trace["model_finish_reason"], reason)

    def test_voice_reply_budget_keeps_complete_audio_and_history(self):
        sentences = (
            " ".join(["Хамелеон"] + ["меняет"] * 28 + ["цвет."]),
            " ".join(["Кристаллы"] + ["отражают"] * 28 + ["свет."]),
            " ".join(["Другие"] + ["причины"] * 28 + ["заметны."]),
        )
        answer = " ".join(sentences)
        frames = (25 * 16000, 30 * 16000, 15 * 16000)
        pcm = b"\x05\x01" * 160
        calls = []

        def synthesize(text, gender):
            calls.append(text)
            if text == "Коротко.":
                return pcm_wav(pcm)
            index = sentences.index(text)
            return pcm_wav(bytes((index + 1, 0)) * frames[index])

        port, auth, _ = self.start_gateway("budget", lambda _: "Объясни явление", synthesize)
        token = "b" * 32

        def request(path, text=None):
            client = HTTPSConnection("127.0.0.1", port, context=self.client_tls, timeout=8)
            try:
                body = {"conversation":token,"name":"Луна","gender":"female","temperament":2}
                if path == "/text-voice":
                    body["audio"] = base64.b64encode(pcm_wav(pcm)).decode("ascii")
                else:
                    body["text"] = text
                client.request("POST", path, json.dumps(body),
                               {"Authorization":auth,"Content-Type":"application/json"})
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                return json.loads(response.read())
            finally:
                client.close()

        with patch("voice_gateway.generate_answer", return_value=answer) as model:
            response = request("/text-voice")
            self.assertEqual(response["answer"], " ".join(sentences[:2]))
            expected_pcm = b"\x01\x00" * frames[0] + bytes(4160) + b"\x02\x00" * frames[1]
            self.assertEqual(base64.b64decode(response["audio"]), pcm_wav(expected_pcm))
            self.assertEqual(calls, list(sentences))
            self.assertEqual(model.call_args.kwargs["voice_seconds"], 60)
            self.assertEqual(request("/text")["history"][-1]["answer"], response["answer"])
            self.assertEqual(request("/text", "Расскажи подробнее")["answer"], answer)
            self.assertIsNone(model.call_args.kwargs["voice_seconds"])
            self.assertEqual(calls, list(sentences))
        with patch("voice_gateway.generate_answer", return_value="Коротко."):
            short = request("/text-voice")
            self.assertEqual(short["answer"], "Коротко.")
            self.assertEqual(base64.b64decode(short["audio"]), pcm_wav(pcm))
            self.assertEqual(calls[-1], "Коротко.")

    def test_voice_reply_oversize_single_phrase_has_spoken_fallback(self):
        pcm = b"\x05\x01" * 160
        original = "Одна слишком длинная фраза."
        fallback = "Не успеваю озвучить весь ответ. Спроси меня о конкретной части."
        calls = []

        def synthesize(text, gender):
            calls.append(text)
            if text == original:
                raise AudioTooLong("phrase")
            self.assertEqual(text, fallback)
            return pcm_wav(pcm)

        port, auth, _ = self.start_gateway("singlelong", lambda _: "Объясни явление", synthesize)
        client = HTTPSConnection("127.0.0.1", port, context=self.client_tls, timeout=5)
        try:
            body = {"conversation":"e"*32,"name":"Луна","gender":"female",
                    "audio":base64.b64encode(pcm_wav(pcm)).decode("ascii")}
            with patch("voice_gateway.generate_answer", return_value=original):
                client.request("POST","/text-voice",json.dumps(body),{"Authorization":auth,"Content-Type":"application/json"})
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                result = json.loads(response.read())
            self.assertEqual(result["answer"], fallback)
            self.assertEqual(base64.b64decode(result["audio"]), pcm_wav(pcm))
            self.assertEqual(calls, [original, fallback])
        finally:
            client.close()

    def test_partner_commands_use_real_tls_pair_and_recorded_audio(self):
        messages = TlsServer(("127.0.0.1", 0), MessagesHandler)
        messages.tls = self.server_tls
        archive = Archive(self.directory / "messages", tts_command=["missing-synthesis-command"])
        messages.archive = archive
        first_token, second_token = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        messages.devices = {"first": {"peer": "second", "token": first_token, "inbox": "test/first"},
                            "second": {"peer": "first", "token": second_token, "inbox": "test/second"}}
        thread = Thread(target=messages.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(messages.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(messages.shutdown)
        origin = f"https://petbox-messages.internal:{messages.server_port}"
        partner = PartnerClient(origin, self.certificate, "first", first_token)
        receiver = PartnerClient(origin, self.certificate, "second", second_token)
        phrases = {1: "отправь обнимашки", 2: "отправь голосовое", 3: "моя настоящая запись",
                   4: "я скоро дома", 5: "слушай"}
        voiced = b"\x04\x00" * 8000
        reply_pcm = b"\x07\x00" * 160
        port, auth, _ = self.start_gateway("partner", lambda pcm: phrases[pcm[0]], lambda *_: pcm_wav(reply_pcm),
                                           partner_client=partner)

        def web(text=None, wav=None, cancel=False):
            client = HTTPSConnection("127.0.0.1", port, context=self.client_tls, timeout=8)
            try:
                body = {"conversation": "d" * 32, "name": "Луна", "gender": "female", "temperament": 2}
                body["text" if wav is None else "audio"] = text if wav is None else base64.b64encode(wav).decode("ascii")
                if cancel:
                    body["cancel_partner"] = True
                client.request("POST", "/text" if wav is None else "/text-voice", json.dumps(body),
                               {"Authorization": auth, "Content-Type": "application/json"})
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                return json.loads(response.read())
            finally:
                client.close()

        self.assertIn("Партнёр ещё не подключён", web("отправь партнёру сердечко")["answer"])
        archive.update_pair("first", "second", 0, True)
        self.assertIn("Партнёр ещё не подключён", web("отправь партнёру сердечко")["answer"])
        archive.update_pair("second", "first", 1, True)
        self.assertEqual(web("отправь партнёру сердечко")["answer"], "Сердечко отправлено.")
        self.assertEqual(web("отправь партнёру поцелуйчик")["answer"], "Поцелуйчик отправлен.")
        self.assertEqual(web("отправь сообщение партнёру")["answer"], "Что передать?")
        self.assertEqual(web("Добрый вечер!")["answer"], "Сообщение отправлено.")
        self.assertEqual(web("передай партнёру, что я скоро дома")["answer"], "Сообщение отправлено.")
        self.assertEqual(web("отправь голосовое")["answer"], "Говори, запишу голосовое.")
        response = web(wav=pcm_wav(voiced))
        self.assertEqual(response["answer"], "Голосовое сообщение отправлено.")
        self.assertEqual(base64.b64decode(response["audio"]), pcm_wav(reply_pcm))
        self.assertEqual(web("отправь сообщение")["answer"], "Что передать?")
        self.assertEqual(web("отмена")["answer"], "Хорошо, не отправляю.")
        self.assertEqual(web("отправь сообщение")["answer"], "Что передать?")
        self.assertEqual(web(cancel=True), {"cancelled": True})
        with patch("voice_gateway.generate_answer", return_value="Понимаю.") as model:
            self.assertEqual(web("я сказал «отправь партнёру сердечко»")["answer"], "Понимаю.")
            model.assert_called_once()
        self.assertEqual(web("отправь сообщение")["answer"], "Что передать?")
        self.assertEqual(web("пока")["answer"], "Пока!")
        self.assertIn("слишком длинное", web("отправь партнёру сообщение " + "Я" * 49)["answer"])
        first = self.speech(port, auth, b"\x01\x00" * 160, name="Luna", temperament=0)
        token = self.assert_reply(first, "Объятие отправлено.", reply_pcm)
        second = self.speech(port, auth, b"\x02\x00" * 160, token=token)
        self.assert_reply(second, "Говори, запишу голосовое.", reply_pcm)
        physical_voice = b"\x03\x00" * 5000
        third = self.speech(port, auth, physical_voice, token=token)
        self.assert_reply(third, "Голосовое сообщение отправлено.", reply_pcm)
        entries = receiver.request("GET", "/messages")["messages"]
        self.assertEqual([(entry["type"], entry["text"]) for entry in entries],
                         [("wish", "Сердечко"), ("wish", "Целую 😘"), ("message", "Добрый вечер!"),
                          ("message", "я скоро дома"), ("message", None), ("wish", "Обнимаю"), ("message", None)])
        self.assertEqual(archive.download(entries[4]["id"], "second", "first").read_bytes(), pcm_wav(voiced))
        self.assertEqual(archive.download(entries[6]["id"], "second", "first").read_bytes(), pcm_wav(physical_voice))
        self.assertTrue(all(entry["audio_id"] is None for entry in entries[:4]))
        cloud_port, cloud_auth, _ = self.start_gateway("cloud", lambda pcm: phrases[pcm[0]], lambda *_: pcm_wav(reply_pcm),
                                                        partner_client=partner, cloud_stream=True)
        prompt = self.speech(cloud_port, cloud_auth, b"\x02\x00" * 160, name="Luna")
        cloud_token = self.assert_reply(prompt, "Говори, запишу голосовое.", reply_pcm)
        cloud_voice = b"\x03\x00" * 4000
        cloud_reply = self.speech(cloud_port, cloud_auth, cloud_voice, token=cloud_token)
        self.assert_reply(cloud_reply, "Голосовое сообщение отправлено.", reply_pcm)
        cloud_entries = receiver.request("GET", "/messages")["messages"]
        self.assertEqual(len(cloud_entries), 8)
        self.assertEqual(archive.download(cloud_entries[-1]["id"], "second", "first").read_bytes(), pcm_wav(cloud_voice))
        incoming_id = receiver.send(text="Ответ партнёра")["id"]
        incoming = partner.request("GET", "/messages?after=0&limit=1")
        self.assertEqual([entry["id"] for entry in incoming["messages"]], [incoming_id])
        first_sent = partner.request("GET", "/messages?after=0&limit=1&direction=sent")
        self.assertEqual(first_sent["messages"][0]["id"], entries[0]["id"])
        next_sent = partner.request("GET", f'/messages?after={first_sent["next_cursor"]}&limit=1&direction=sent')
        self.assertEqual(next_sent["messages"][0]["id"], entries[1]["id"])
        latest = partner.history(limit=3)
        self.assertEqual([item["id"] for item in latest["messages"]],
                         [cloud_entries[-2]["id"], cloud_entries[-1]["id"], incoming_id])
        older = partner.history(latest["previous_cursor"], 3)
        self.assertLess(older["messages"][-1]["seq"], latest["messages"][0]["seq"])
        self.assertEqual(partner.download(entries[4]["id"]), pcm_wav(voiced))
        self.assertEqual(receiver.download(entries[4]["id"]), pcm_wav(voiced))
        with archive.database() as db:
            count = dict(db.execute("SELECT topic,COUNT(*) FROM outbox WHERE body=? GROUP BY topic",
                                    (b'{"event":"messages_changed"}',)).fetchall())
        self.assertEqual(count, {"test/first":9, "test/second":9})
        archive.update_pair("second", "first", 2, False)
        with self.assertRaises(PartnerError):
            partner.history()
        with self.assertRaises(PartnerError):
            partner.download(entries[4]["id"])
        self.assertIn("Партнёр ещё не подключён", web("отправь цветок партнёру")["answer"])
        with patch.object(partner, "pair", side_effect=PartnerError("messages_unavailable", 503)):
            self.assertIn("Не удалось подтвердить", web("отправь сердечко")["answer"])

    def assert_reply(self, response, answer, pcm):
        status, headers, body = response
        self.assertEqual(status, 200, body)
        self.assertEqual(headers["Content-Type"], REPLY_PCM_MEDIA)
        self.assertEqual(headers[VOICE_STATE_HEADER], "ok")
        self.assertEqual(base64.b64decode(headers["X-PetBox-Answer"]).decode("utf-8"), "ANSWER " + answer)
        self.assertEqual(body, pcm)
        token = headers[CONVERSATION_HEADER]
        self.assertRegex(token, r"^[0-9a-f]{32}$")
        return token

    def test_parallel_recognition(self):
        self.check_overlap("recognition")

    def test_parallel_generation(self):
        self.check_overlap("generation")

    def test_parallel_synthesis(self):
        self.check_overlap("synthesis")

    def test_new_fact_request_uses_conversation_and_excludes_previously_told_facts(self):
        phrases = ("я же сказал я не хочу говорить о себе давай ты что нибудь расскажи интересное",
                   "расскажи интересный факт", "еще", "по поводу того факта")
        answers = ("У осьминогов три сердца.", "У Венеры сутки длиннее года.",
                   "Некоторые грибы светятся в темноте.", "Что именно тебя интересует?")
        self.assertTrue(novelty_request("расскажи что-нибудь интересное"))
        self.assertTrue(novelty_request("давай ты что нибудь расскажи интересно"))
        self.assertTrue(novelty_request("еще", ((phrases[1], answers[1]), ("еще", answers[2]))))
        self.assertFalse(novelty_request("еще", (("расскажи подробнее", answers[1]),)))
        self.assertFalse(novelty_request("расскажи интересный факт про космос"))
        self.assertFalse(novelty_request("расскажи интересный факт и включи музыку"))

        pcm = b"\x05\x20"
        port, auth, _ = self.start_gateway("Alpha", lambda audio: phrases[audio[0]],
                                          lambda spoken, gender: pcm_wav(pcm), profile="alpha.json")
        catalog = "23;0;0;0;0;3;1\nУтренний мотив\0".encode()

        def complete(endpoint, prompt, **options):
            messages = prompt["messages"]
            index = phrases.index(messages[-1]["content"])
            system = messages[0]["content"]
            if index < 3:
                self.assertNotIn("response_format", prompt)
                self.assertEqual(prompt["temperature"], 0.8)
                self.assertIn("не повторяй тот же смысл", system)
                self.assertIn("перечень исключений", system)
                if index:
                    self.assertIn(answers[0], system)
                if index == 2:
                    self.assertIn({"role": "assistant", "content": answers[1]}, messages)
            else:
                self.assertNotIn("Пользователь просит новый занимательный факт", system)
                self.assertNotEqual(prompt["temperature"], 0.8)
            answer = answers[index]
            if "response_format" in prompt:
                answer = json.dumps({"steps": [], "answer": answer}, ensure_ascii=False)
            return json.dumps({"choices": [{"message": {"content": answer}}]}, ensure_ascii=False).encode()

        with patch("voice_gateway.local_completion", side_effect=complete):
            first = self.speech(port, auth, b"\x00\x20", name="Alpha", catalog=catalog)
            self.assert_reply(first, answers[0], pcm)
            second = self.speech(port, auth, b"\x01\x20", name="Alpha", catalog=catalog)
            token = self.assert_reply(second, answers[1], pcm)
            third = self.speech(port, auth, b"\x02\x20", token=token)
            self.assert_reply(third, answers[2], pcm)
            fourth = self.speech(port, auth, b"\x03\x20", token=token)
            self.assert_reply(fourth, answers[3], pcm)

    def test_persistent_memory_with_catalog_keeps_new_tokens_and_isolates_profiles(self):
        memory = self.directory / "shared.sqlite3"
        catalog = "23;0;0;0;0;3;1\nУтренний мотив\0".encode()
        phrases = ("я люблю наблюдать за совами", "какая птица мне нравится", "а что именно",
                   "дай музыке отдохнуть", "ты уверена", "мы это обсуждали")
        audio = b"\x05\x00"

        def recognize(pcm):
            return phrases[pcm[0]]

        def synthesize(spoken, gender):
            return pcm_wav(audio)

        first_port, auth, _ = self.start_gateway("Alpha", recognize, synthesize, memory_path=memory,
                                                profile="alpha.json")
        prompts = []

        def complete(endpoint, prompt, **options):
            prompts.append(prompt)
            messages = prompt["messages"]
            phrase = messages[-1]["content"]
            system = messages[0]["content"]
            has_memory = "recent_conversations" in system
            if phrase == phrases[1]:
                self.assertNotIn("response_format", prompt)
            else:
                self.assertIn("response_format", prompt)
            steps = []
            if phrase == phrases[0]:
                self.assertFalse(has_memory)
                answer = "Ты любишь сов."
            elif phrase == phrases[1]:
                self.assertEqual(len(messages), 2)
                self.assertIn(phrases[0], system)
                self.assertIn("Ты любишь сов.", system)
                answer = "Ты рассказывала про сов."
            elif phrase == phrases[2]:
                self.assertIn("Ты рассказывала про сов.", messages[-2]["content"])
                self.assertIn(phrases[0], system)
                answer = "Про наблюдение за птицами."
            elif phrase == phrases[3]:
                self.assertFalse(has_memory)
                steps = [{"action": "MUSIC_PAUSE", "index": 0, "query": None}]
                answer = ""
            elif phrase == phrases[4]:
                # Модель ошибочно предлагает команду после чтения старого контекста.
                if has_memory:
                    steps = [{"action": "MUSIC_PAUSE", "index": 0, "query": None}]
                answer = "" if has_memory else "Давай уточним."
            else:
                self.assertFalse(has_memory)
                answer = "Пока нет."
            content = (json.dumps({"steps": steps, "answer": answer}, ensure_ascii=False)
                       if "response_format" in prompt else answer)
            return json.dumps({"choices": [{"message": {"content": content}}]}).encode()

        with patch("voice_gateway.local_completion", side_effect=complete):
            first = self.speech(first_port, auth, b"\x00\x00", name="Alpha", catalog=catalog)
            first_token = self.assert_reply(first, "Ты любишь сов.", audio)
            restarted, _, store = self.start_gateway("Alpha", recognize, synthesize, memory_path=memory,
                                                     profile="alpha.json")
            fresh = self.speech(restarted, auth, b"\x01\x00", name="Alpha", catalog=catalog)
            token = self.assert_reply(fresh, "Ты рассказывала про сов.", audio)
            self.assertNotEqual(token, first_token)
            self.assertEqual(store.load(token), ((phrases[1], "Ты рассказывала про сов."),))
            follow = self.speech(restarted, auth, b"\x02\x00", token=token)
            self.assertEqual(self.assert_reply(follow, "Про наблюдение за птицами.", audio), token)
            command = self.speech(restarted, auth, b"\x03\x00", name="Alpha", catalog=catalog)
            self.assertEqual(command[2], b"PLAN MUSIC PAUSE")
            before = len(prompts)
            fallback = self.speech(restarted, auth, b"\x04\x00", name="Alpha", catalog=catalog)
            self.assert_reply(fallback, "Давай уточним.", audio)
            self.assertEqual(len(prompts) - before, 2)
            for name, profile in (("Beta", "alpha.json"), ("Alpha", "beta.json")):
                other, other_auth, _ = self.start_gateway(name, recognize, synthesize, memory_path=memory,
                                                         profile=profile)
                reply = self.speech(other, other_auth, b"\x05\x00", name=name, catalog=catalog)
                self.assert_reply(reply, "Пока нет.", audio)
        self.assertIsNone(conversation_memory_scope(self.directory / "alpha.json", None))

    def check_overlap(self, stage):
        alpha_started = Event()
        release_alpha = Event()
        alpha_input = b"\x01\x00"
        beta_input = b"\x02\x00"
        followup_input = b"\x03\x00"
        alpha_audio = b"\x04\x00"
        beta_audio = b"\x05\x00"
        alpha_text = "Расскажи про лису"
        beta_text = "Расскажи про сову"
        followup_text = "Расскажи подробнее"

        def pause_alpha(current_stage):
            if stage == current_stage:
                alpha_started.set()
                self.assertTrue(release_alpha.wait(10), f"Первый шлюз не дождался завершения проверки: {stage}")

        def recognize_alpha(pcm):
            if pcm == followup_input:
                return followup_text
            self.assertEqual(pcm, alpha_input)
            pause_alpha("recognition")
            return alpha_text

        def recognize_beta(pcm):
            return {beta_input: beta_text, followup_input: followup_text}[pcm]

        def answer(endpoint, model, transcript, history, *, name, **options):
            self.assertEqual(name, model)
            if transcript == followup_text:
                previous = alpha_text if model == "Alpha" else beta_text
                self.assertEqual(history, ((previous, f"{model}: {previous}"),))
            else:
                self.assertEqual(history, ())
                if model == "Alpha":
                    pause_alpha("generation")
            return f"{name}: {transcript}"

        def synthesize_alpha(spoken, gender):
            self.assertTrue(spoken.startswith("Alpha: "))
            if alpha_text in spoken:
                pause_alpha("synthesis")
            return pcm_wav(alpha_audio)

        def synthesize_beta(spoken, gender):
            self.assertTrue(spoken.startswith("Beta: "))
            return pcm_wav(beta_audio)

        alpha_port, alpha_auth, alpha_store = self.start_gateway("Alpha", recognize_alpha, synthesize_alpha)
        beta_port, beta_auth, beta_store = self.start_gateway("Beta", recognize_beta, synthesize_beta)
        with patch("voice_gateway.generate_answer", side_effect=answer), ThreadPoolExecutor(max_workers=1) as pool:
            alpha = pool.submit(self.speech, alpha_port, alpha_auth, alpha_input, name="Alpha")
            try:
                self.assertTrue(alpha_started.wait(5), f"Первый шлюз не дошёл до этапа: {stage}")
                beta = self.speech(beta_port, beta_auth, beta_input, name="Beta")
                beta_token = self.assert_reply(beta, f"Beta: {beta_text}", beta_audio)
                self.assertFalse(alpha.done())
            finally:
                release_alpha.set()
            alpha_token = self.assert_reply(alpha.result(timeout=5), f"Alpha: {alpha_text}", alpha_audio)
            self.assertNotEqual(alpha_token, beta_token)
            wrong_auth = self.speech(beta_port, alpha_auth, followup_input, token=beta_token)
            self.assertEqual(wrong_auth[0], 401)
            wrong_token = self.speech(beta_port, beta_auth, followup_input, token=alpha_token)
            self.assertEqual(wrong_token[0], 409)
            alpha_reply = self.speech(alpha_port, alpha_auth, followup_input, token=alpha_token)
            beta_reply = self.speech(beta_port, beta_auth, followup_input, token=beta_token)
            self.assertEqual(self.assert_reply(alpha_reply, f"Alpha: {followup_text}", alpha_audio), alpha_token)
            self.assertEqual(self.assert_reply(beta_reply, f"Beta: {followup_text}", beta_audio), beta_token)

        self.assertEqual(alpha_store.load(beta_token), ())
        self.assertEqual(beta_store.load(alpha_token), ())


if __name__ == "__main__":
    unittest.main()
