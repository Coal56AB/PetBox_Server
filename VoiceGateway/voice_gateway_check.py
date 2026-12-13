import base64
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPSConnection
from pathlib import Path
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from voice_gateway import (
    CONVERSATION_HEADER, NAME_HEADER, REPLY_HEADER, REPLY_PCM_MEDIA, STREAM_MEDIA, VOICE_STATE_HEADER,
    Conversations, SpeechHandler, VoiceServer, pcm_wav,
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

    def start_gateway(self, name, recognize, synthesize):
        server = VoiceServer(("127.0.0.1", 0), SpeechHandler)
        self.addCleanup(server.server_close)
        auth = "Basic " + base64.b64encode(f"petbox:{name * 32}".encode("ascii")).decode("ascii")
        store = VoiceHistory(self.directory / f"{name}.sqlite3")
        server.tls = self.server_tls
        server.device_auth = auth.encode("ascii")
        server.conversations = Conversations(store)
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

    def speech(self, port, auth, pcm, *, token="new", name=None):
        headers = {
            "Authorization": auth,
            "Content-Type": STREAM_MEDIA,
            REPLY_HEADER: "pcm16",
            CONVERSATION_HEADER: token,
            VOICE_STATE_HEADER: "full" if name is not None else "same",
        }
        if name is not None:
            headers[NAME_HEADER] = name
        client = HTTPSConnection("127.0.0.1", port, context=self.client_tls, timeout=5)
        try:
            client.request("POST", "/speech", [pcm], headers, encode_chunked=True)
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
