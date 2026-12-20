from pathlib import Path
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ESP32" / "tools"))
from interactions import Interactions
from remote_settings import RequestError
from services import ServiceError


class InteractionsCheck(unittest.TestCase):
    def setUp(self):
        profiles = {"luna": {"label": "Луна", "voice_origin": "https://127.0.0.1:8001",
                             "voice_token_env": "VOICE_TEST_KEY", "messages_origin": "https://127.0.0.1:8002",
                             "messages_id": "speaker-a", "messages_token_env": "MESSAGE_TEST_KEY"}}
        self.interactions = Interactions(Path("."), profiles)
        environment = patch.dict(os.environ, VOICE_TEST_KEY="test-voice", MESSAGE_TEST_KEY="test-message")
        environment.start()
        self.addCleanup(environment.stop)

    @patch("interactions.local_request", return_value={"answer": "Привет"})
    def test_chat_partitions_by_account(self, request):
        self.interactions.chat("luna", "alice", "Привет")
        first = request.call_args.kwargs["body"]["conversation"]
        self.interactions.chat("luna", "alice", "Как дела?")
        self.assertEqual(first, request.call_args.kwargs["body"]["conversation"])
        self.interactions.chat("luna", "bob", "Привет")
        self.assertNotEqual(first, request.call_args.kwargs["body"]["conversation"])

    @patch("interactions.local_request", return_value={"question": "Привет", "answer": "Привет", "audio": "AA=="})
    def test_voice_and_text_share_token(self, request):
        self.interactions.chat("luna", "alice", "Привет")
        token = request.call_args.kwargs["body"]["conversation"]
        self.interactions.voice_chat("luna", "alice", "AA==")
        self.assertEqual(request.call_args.args[1], "/text-voice")
        body = request.call_args.kwargs["body"]
        self.assertEqual(body["conversation"], token)
        self.assertEqual(body["audio"], "AA==")
        self.assertEqual(request.call_args.kwargs["timeout"], 120)
        self.assertEqual(request.call_args.kwargs["response_limit"], 3_000_000)

    @patch("interactions.local_request")
    def test_voice_failure_is_reported_without_repeating_request(self, request):
        for error, expected in ((ServiceError("upstream_422", status=422, code="no_speech"), (422, "no_speech")),
                                (ServiceError("upstream_504", status=504, code="stt_timeout"), (504, "chat_timeout")),
                                (ServiceError("timeout"), (504, "chat_timeout")),
                                (ServiceError("upstream_400", status=400, code="invalid_wav"), (400, "invalid_wav"))):
            request.reset_mock()
            request.side_effect = error
            with self.assertRaises(RequestError) as caught:
                self.interactions.voice_chat("luna", "alice", "AA==")
            self.assertEqual((caught.exception.status, caught.exception.code), expected)
            request.assert_called_once()
        request.reset_mock()
        with self.assertRaises(RequestError):
            self.interactions.voice_chat("luna", "alice", "A" * 641369)
        request.assert_not_called()

    @patch("Messages.partner_client.PartnerClient.request")
    def test_message_uses_current_server_pair(self, request):
        def send(method, path, body=None, **options):
            if method == "GET":
                return {"peer": "speaker-b", "revision": 4, "consent": True, "peer_consent": True}
            return {"id": body["id"], "state": "server_saved"}
        request.side_effect = send
        result = self.interactions.message("luna", "Привет")
        self.assertEqual(request.call_args.args[1], "/messages")
        body = request.call_args.args[2]
        self.assertEqual(body["sender_id"], "speaker-a")
        self.assertEqual(body["recipient_id"], "speaker-b")
        self.assertEqual(body["id"], result["id"])
        self.assertEqual(request.call_args.kwargs["revision"], 4)
        self.assertTrue(request.call_args.kwargs["text_only"])
        self.assertEqual(result["state"], "server_saved")

    @patch("Messages.partner_client.PartnerClient.request", return_value={"peer": "speaker-b", "revision": 4,
                            "consent": True, "peer_consent": False})
    def test_message_requires_both_consents(self, request):
        with self.assertRaises(RequestError) as error:
            self.interactions.message("luna", "Привет")
        self.assertEqual(error.exception.code, "pair_inactive")
        request.assert_called_once()
        with self.assertRaises(RequestError) as error:
            self.interactions.message("luna", "Я" * 49)
        self.assertEqual(error.exception.code, "message_too_long")

    @patch("interactions.local_request", return_value={"answer": "Привет"})
    def test_device_temperament_is_forwarded(self, request):
        for value in (0, 1, 2):
            self.interactions.chat("luna", "alice", "Привет", temperament=value)
            self.assertEqual(request.call_args.kwargs["body"]["temperament"], value)


if __name__ == "__main__":
    unittest.main()
