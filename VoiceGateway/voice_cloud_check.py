from datetime import datetime, timezone
from email.utils import format_datetime
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from voice_cloud import (
    GroqTranscription, RequestError, STT_DEFAULT_RETRY_SECONDS, STT_MAX_RETRY_SECONDS,
    TranscriptionFallback, TranscriptionRateLimit,
)
from voice_gateway import SpeechHandler, main, pcm_wav


class VoiceCloudCheck(unittest.TestCase):
    def test_confident_quiet_candidate_avoids_cloud_and_uncertain_one_is_reused(self):
        wav = b"example wav"
        primary = Mock(return_value="который сейчас час")
        reserve = Mock()
        candidate = Mock(side_effect=[("который час", True), ("", True), ("который час", False)])
        transcription = TranscriptionFallback(primary, reserve, check_quiet_speech=True, quiet_candidate=candidate)
        self.assertEqual(transcription.recognize(wav, quiet_wake=True), "который час")
        self.assertEqual(transcription.recognize(wav, followup=True), "")
        primary.assert_not_called()
        self.assertEqual(transcription.recognize(wav, quiet_wake=True), "который сейчас час")
        primary.assert_called_once_with(wav)
        reserve.assert_not_called()

    def test_quiet_candidate_discards_isolated_fragments(self):
        primary = Mock(return_value="а")
        candidate = Mock(side_effect=[("на", False), ("А?", True)])
        transcription = TranscriptionFallback(primary, Mock(), check_quiet_speech=True, quiet_candidate=candidate)
        self.assertEqual(transcription.recognize(b"wood creak", quiet_wake=True), "")
        self.assertEqual(transcription.recognize(b"wood creak", followup=True), "")
        primary.assert_not_called()

    def test_barge_prefers_local_recognizer_and_keeps_empty_result(self):
        wav = b"example wav"
        primary = Mock(return_value="спасибо")
        reserve = Mock(side_effect=["который сейчас час", "", RuntimeError("unavailable")])
        transcription = TranscriptionFallback(primary, reserve, local_barge=True)
        self.assertEqual(transcription.recognize(wav, barge=True), "который сейчас час")
        self.assertEqual(transcription.recognize(wav, barge=True), "")
        primary.assert_not_called()
        reserve.assert_called_with(wav, followup=True)
        self.assertEqual(transcription.recognize(wav, barge=True), "спасибо")
        primary.assert_called_once_with(wav)

    def test_quiet_wake_checks_cloud_text_against_local_speech(self):
        wav = b"example wav"
        primary = Mock(return_value="продолжение следует")
        reserve = Mock(return_value="")
        transcription = TranscriptionFallback(primary, reserve, check_quiet_speech=True)
        self.assertEqual(transcription.recognize(wav, quiet_wake=True), "")
        reserve.assert_called_once_with(wav, followup=True)

        reserve.return_value = "так"
        self.assertEqual(transcription.recognize(wav, quiet_wake=True), "")
        self.assertEqual(transcription.recognize(wav, followup=True), "")

        primary.return_value = "который сейчас час"
        reserve.return_value = "который час"
        self.assertEqual(transcription.recognize(wav, quiet_wake=True), "который сейчас час")

        primary.return_value = reserve.return_value = "да"
        self.assertEqual(transcription.recognize(wav, quiet_wake=True), "да")

        reserve.reset_mock()
        self.assertEqual(transcription.recognize(wav), "да")
        reserve.assert_not_called()

    def test_rate_limit_uses_local_reserve_until_retry_after_expires(self):
        with patch.dict(os.environ, {"PETBOX_TEST_STT_KEY": "test-key"}):
            primary = GroqTranscription({"key_env": "PETBOX_TEST_STT_KEY"})
        reserve = Mock(return_value="местная команда")
        transcription = TranscriptionFallback(primary.recognize, reserve)
        wav = b"example wav"
        with patch("voice_cloud.CloudConnection") as connect, patch("voice_cloud.time.monotonic") as clock:
            response = connect.return_value.getresponse.return_value.__enter__.return_value
            response.status = 429
            response.getheader.return_value = "864"
            clock.return_value = 100
            self.assertEqual(transcription.recognize(wav), "местная команда")
            response.getheader.assert_called_once_with("Retry-After")
            response.read1.assert_not_called()
            clock.return_value = 963
            self.assertEqual(transcription.recognize(wav), "местная команда")
            self.assertEqual(connect.return_value.request.call_count, 1)
            self.assertEqual(reserve.call_count, 2)
            reserve.assert_called_with(wav)

            clock.return_value = 964
            response.status = 200
            response.read1.side_effect = [b'{"text": "Test"}', b""]
            self.assertEqual(transcription.recognize(wav), "test")
            self.assertEqual(connect.return_value.request.call_count, 2)
            self.assertEqual(reserve.call_count, 2)

    def test_retry_after_accepts_http_date_and_bounds_delay(self):
        header_date = format_datetime(datetime.fromtimestamp(1000, timezone.utc), usegmt=True)
        with patch("voice_cloud.time.monotonic", return_value=200), patch("voice_cloud.time.time", return_value=994):
            for header, delay in ((None, STT_DEFAULT_RETRY_SECONDS), ("invalid", STT_DEFAULT_RETRY_SECONDS),
                                  ("0", 1), ("9999999", STT_MAX_RETRY_SECONDS), (header_date, 6)):
                with self.subTest(header=header):
                    self.assertEqual(TranscriptionRateLimit(header).retry_at, 200 + delay)

    def test_temporary_errors_only_use_reserve_for_current_request(self):
        for status in (502, 504):
            with self.subTest(status=status):
                primary = Mock(side_effect=[RequestError(status, "stt_cloud_failed"), ""])
                reserve = Mock(return_value="местная команда")
                transcription = TranscriptionFallback(primary, reserve)
                self.assertEqual(transcription.recognize(b"first"), "местная команда")
                self.assertEqual(transcription.recognize(b"second"), "")
                self.assertEqual(primary.call_count, 2)
                reserve.assert_called_once_with(b"first")

    def test_unrelated_error_is_preserved(self):
        error = RequestError(413, "phrase_too_long")
        reserve = Mock()
        transcription = TranscriptionFallback(Mock(side_effect=error), reserve)
        with self.assertRaises(RequestError) as raised:
            transcription.recognize(b"example wav")
        self.assertIs(raised.exception, error)
        reserve.assert_not_called()

    def test_gateway_loads_gigaam_reserve_for_wav_only_and_keeps_followup(self):
        config = {
            "listen": {"cert": "cert.pem", "key": "key.pem"},
            "llm_backend": "local", "llama_url": "http://127.0.0.1:8080/v1/chat/completions",
            "llama_model": "local", "stt_backend": "groq",
            "cloud_stt_fallback": "gigaam", "gigaam_model": "gigaam",
            "tts_backend": "piper", "piper": {"female": "female.onnx", "male": "male.onnx"},
        }
        with (TemporaryDirectory() as directory, patch("voice_gateway.ssl.SSLContext"),
              patch("voice_gateway.PiperSynthesizer"), patch("voice_gateway.VoiceServer") as server_factory,
              patch("voice_gateway.GroqTranscription") as groq, patch("voice_asr.GigaAm") as gigaam,
              patch("builtins.print")):
            path = Path(directory) / "voice.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            groq.return_value.recognize.side_effect = RequestError(502, "stt_cloud_failed")
            gigaam.return_value.recognize_pcm.return_value = "поставь музыку на паузу"
            gigaam.return_value.recognize_candidate.return_value = None, False
            main(path)
            gigaam.assert_called_once_with(path.resolve().parent / "gigaam", threads=1)

            handler = SpeechHandler.__new__(SpeechHandler)
            handler.server = server_factory.return_value.__enter__.return_value
            self.assertFalse(handler.supports_pcm())
            pcm = b"\x01\x00"
            wav = pcm_wav(pcm)
            self.assertEqual(handler.server.cloud_stt.recognize(wav, followup=True), "поставь музыку на паузу")
            groq.return_value.recognize.assert_called_once_with(wav)
            gigaam.return_value.recognize_pcm.assert_called_once_with(pcm, followup=True)


if __name__ == "__main__":
    unittest.main()
