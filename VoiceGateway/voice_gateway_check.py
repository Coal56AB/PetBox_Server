import base64
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPSConnection
import json
from pathlib import Path
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from voice_gateway import (
    CONTEXT_HEADER, CONVERSATION_HEADER, NAME_HEADER, REPLY_HEADER, REPLY_PCM_MEDIA, STREAM_MEDIA, VOICE_STATE_HEADER,
    Conversations, SpeechHandler, VoiceServer, conversation_memory_scope, novelty_request, pcm_wav,
)
from voice_history import VoiceHistory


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
        key = self.directory / "localhost-key.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
             "-out", str(certificate), "-keyout", str(key)],
            capture_output=True, check=True, timeout=15,
        )
        self.server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.server_tls.load_cert_chain(certificate, key)
        self.client_tls = ssl.create_default_context(cafile=str(certificate))

    def start_gateway(self, name, recognize, synthesize, *, memory_path=None, profile=None):
        server = VoiceServer(("127.0.0.1", 0), SpeechHandler)
        self.addCleanup(server.server_close)
        auth = "Basic " + base64.b64encode(f"petbox:{name * 32}".encode("ascii")).decode("ascii")
        store = VoiceHistory(memory_path or self.directory / f"{name}.sqlite3")
        server.tls = self.server_tls
        server.device_auth = auth.encode("ascii")
        scope = conversation_memory_scope(self.directory / profile, server.device_auth) if profile else None
        server.conversations = Conversations(store, memory_scope=scope)
        server.music_planner = profile is not None
        server.gigaam = SimpleNamespace(stream=lambda: Recognition(recognize))
        server.recognizer_factory = None
        server.llama_endpoint = None
        server.llama_model = name
        server.piper = SimpleNamespace(synthesize=synthesize)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server.server_port, auth, store

    def speech(self, port, auth, pcm, *, token="new", name=None, catalog=b""):
        headers = {
            "Authorization": auth,
            "Content-Type": STREAM_MEDIA,
            REPLY_HEADER: "pcm16",
            CONVERSATION_HEADER: token,
            VOICE_STATE_HEADER: "full" if name is not None else "same",
        }
        if name is not None:
            headers[NAME_HEADER] = name
        if catalog:
            headers[CONTEXT_HEADER] = str(len(catalog))
        client = HTTPSConnection("127.0.0.1", port, context=self.client_tls, timeout=5)
        try:
            client.request("POST", "/speech", [catalog, pcm] if catalog else [pcm], headers, encode_chunked=True)
            response = client.getresponse()
            return response.status, response.headers, response.read()
        finally:
            client.close()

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
