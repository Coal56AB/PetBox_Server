from datetime import datetime, timezone
from email.utils import format_datetime
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

from voice_cloud import (
    GroqTranscription, RequestError, STT_DEFAULT_RETRY_SECONDS, STT_MAX_RETRY_SECONDS,
    TranscriptionFallback, TranscriptionRateLimit, corroborates_independent_long,
)
from voice_gateway import SpeechHandler, main, pcm_wav, recognize
from voice_asr import RATE, STREAM_PREPARE_PAUSE_BYTES


class VoiceCloudCheck(unittest.TestCase):
    def test_streamed_quiet_fallback_discards_isolated_noise_particle(self):
        pcm = b"\x01\x00" * (2 * RATE)
        for word, expected in (("а", ""), ("А?", ""), ("да", "да"), ("который час", "который час")):
            for entry in ("quiet_wake", "followup"):
                fallback = TranscriptionFallback(Mock(side_effect=TranscriptionRateLimit("60")), Mock(),
                                                 quiet_candidate=Mock(return_value=(word, False, False)),
                                                 check_quiet_speech=True)
                stream = fallback.prepare_stream(entry, pcm_wav)
                stream.feed(pcm, bytearray(pcm))
                trace = {}
                result = fallback.recognize(pcm_wav(pcm), quiet_wake=entry == "quiet_wake",
                                            followup=entry == "followup", prepared=stream, trace=trace)
                self.assertEqual(result, expected)
                if not expected:
                    self.assertEqual(trace.get("stt_decision"), "local_incomplete")

    def test_long_independent_corroboration_requires_full_ordered_match_and_confidence(self):
        speech = "расскажи подробно как возникают морские приливы и отливы"
        for heard, confidence, expected in (
            (speech, .99, True), (speech.replace("возникают", "возникает"), .85, True),
            (speech, .74, False), (speech.replace("морские ", ""), 1, False),
            (speech.replace("морские", "множество"), 1, False), (speech + " завтра", 1, False),
            (speech.replace("приливы и отливы", "отливы и приливы"), 1, False),
            ("включи музыку", 1, False),
        ):
            self.assertEqual(corroborates_independent_long(speech, heard, confidence), expected)

    def test_independent_only_checks_uncertain_complete_long_audio_when_cloud_unavailable(self):
        pcm = b"\x01\x00" * (5 * RATE + RATE // 3)
        pause = bytes(STREAM_PREPARE_PAUSE_BYTES)
        tail = bytes(RATE)
        prefix = "подробно расскажи как образуются облака почему идет дождь"
        full = "расскажи подробно как возникают морские приливы и отливы"
        for candidate, heard, expected, calls in (
            ((full,False,True), full.replace("возникают", "возникает"), full, 1),
            ((full,False,True), prefix, "", 1),
            ((full,True,False), full, "", 0),
            (("",False,True), full, "", 0),
        ):
            independent = Mock(return_value=(heard,.95))
            fallback = TranscriptionFallback(Mock(side_effect=TranscriptionRateLimit("60")),Mock(),
                                             quiet_candidate=Mock(return_value=candidate),check_quiet_speech=True,
                                             prepared_candidate=Mock(return_value=(prefix,False,True)),
                                             independent_candidate=independent)
            stream = fallback.prepare_stream("quiet_wake",pcm_wav)
            audio = bytearray()
            for block in (pcm,pause,tail):
                audio.extend(block)
                stream.feed(block,audio)
            trace = {}
            result = fallback.recognize(pcm_wav(audio),quiet_wake=True,prepared=stream,trace=trace)
            self.assertEqual(result, expected)
            self.assertEqual(independent.call_count,calls)
            if calls:
                independent.assert_called_once_with(pcm_wav(audio))

    def test_vosk_word_confidence_requires_all_words(self):
        engine = Mock()
        engine.AcceptWaveform.side_effect = [True,False]
        engine.Result.return_value = json.dumps({"text":"привет","result":[{"conf":.9}]})
        engine.FinalResult.return_value = json.dumps({"text":"мир","result":[{"conf":.8}]})
        wav = pcm_wav(bytes(RATE * 2 * 2 // 5))
        factory = Mock(return_value=engine)
        self.assertEqual(recognize(Mock(),factory,wav,word_confidence=True),("привет мир",.8))
        engine.SetWords.assert_called_once_with(True)
        engine.AcceptWaveform.side_effect = [True,False]
        engine.FinalResult.return_value = json.dumps({"text":"мир"})
        self.assertEqual(recognize(Mock(),factory,wav,word_confidence=True),("привет мир",0))

    def test_stream_prepares_ctc_before_eof_and_preserves_cloud_gate(self):
        pcm = b"\x01\x00" * 16000
        pause = bytes(6400)
        candidate = Mock(return_value=("включить музыка", False, True))
        primary = Mock(return_value="посторонний текст")
        fallback = TranscriptionFallback(primary, Mock(), check_quiet_speech=True, quiet_candidate=candidate)
        stream = fallback.prepare_stream("quiet_wake", pcm_wav)
        audio = bytearray()
        for block in (pcm, pause):
            audio.extend(block)
            stream.feed(block, audio)
        stream.finish(wait=True)
        candidate.assert_called_once_with(pcm_wav(audio))
        self.assertEqual(fallback.recognize(pcm_wav(audio), quiet_wake=True, prepared=stream), "")
        candidate.assert_called_once()
        primary.assert_called_once()

    def test_stream_only_reuses_confident_result_after_unchanged_silent_tail(self):
        candidate = Mock(return_value=("включи музыку", True, False))
        fallback = TranscriptionFallback(Mock(), Mock(), quiet_candidate=candidate)
        pcm = b"\x01\x00" * 16000
        pause = bytes(6400)
        for continuation, expected in ((bytes(3200), candidate.return_value), (pcm, None)):
            stream = fallback.prepare_stream("followup", pcm_wav)
            audio = bytearray()
            for block in (pcm, pause, continuation):
                audio.extend(block)
                stream.feed(block, audio)
                if block == pause:
                    stream.finish(wait=True)
            self.assertEqual(stream.finish(wait=True), expected)
        self.assertEqual(candidate.call_count, 2)

    def test_long_stream_uses_confident_candidate_and_preserves_corroboration(self):
        pcm = b"\x01\x00" * (5 * RATE + RATE // 3)
        pause = bytes(STREAM_PREPARE_PAUSE_BYTES)
        tail = bytes(2 * RATE * 2)
        sample = "подробно расскажи как образуются облака"
        candidate = Mock(return_value=(sample,True,False))
        primary = Mock(return_value="посторонний текст")
        reserve = Mock()
        fallback = TranscriptionFallback(primary,reserve,check_quiet_speech=True,quiet_candidate=candidate)
        stream = fallback.prepare_stream("quiet_wake",pcm_wav)
        audio = bytearray()
        for block in (pcm,pause,tail):
            audio.extend(block)
            stream.feed(block,audio)
        stream.finish(wait=True)
        self.assertEqual(fallback.recognize(pcm_wav(audio),quiet_wake=True,prepared=stream),sample)
        primary.assert_not_called()
        candidate.assert_called_once_with(pcm_wav(pcm + pause))
        uncertain = (sample,False,True)
        self.assertEqual(fallback.recognize(pcm_wav(audio),quiet_wake=True,prepared=uncertain),"")
        primary.side_effect = RequestError(504,"stt_cloud_failed")
        self.assertEqual(fallback.recognize(pcm_wav(audio),quiet_wake=True,prepared=uncertain),"")
        reserve.assert_not_called()

    def test_barge_keeps_short_preparation_boundary(self):
        reserve = Mock(return_value="длинная реплика")
        fallback = TranscriptionFallback(Mock(),reserve,local_barge=True)
        stream = fallback.prepare_stream("barge",pcm_wav)
        audio = bytearray(b"\x01\x00" * (5 * RATE + 1))
        stream.feed(audio,audio)
        pause = bytes(STREAM_PREPARE_PAUSE_BYTES)
        audio.extend(pause)
        stream.feed(pause,audio)
        self.assertIsNone(stream.finish())
        reserve.assert_not_called()
        self.assertEqual(fallback.recognize(pcm_wav(audio),barge=True),"длинная реплика")

    def test_async_reader_and_cloud_do_not_wait_for_pending_local_preparation(self):
        pcm = b"\x01\x00" * (5 * RATE + RATE // 3)
        pause = bytes(STREAM_PREPARE_PAUSE_BYTES)
        tail = bytes(RATE * 2)
        local_started, local_release, reader_done, cloud_started = Event(), Event(), Event(), Event()
        self.addCleanup(local_release.set)
        result = []

        def candidate(wav, *, cancelled, remember):
            local_started.set()
            self.assertTrue(local_release.wait(2))
            return "подробно расскажи как образуются облака", False, True

        def primary(wav):
            cloud_started.set()
            return "подробно расскажи как образуются облака"

        reserve = Mock()
        fallback = TranscriptionFallback(primary,reserve,check_quiet_speech=True,quiet_candidate=Mock(),
                                         prepared_candidate=Mock(side_effect=candidate))
        stream = fallback.prepare_stream("quiet_wake",pcm_wav)
        audio = bytearray()

        def receive():
            for block in (pcm,pause,tail):
                audio.extend(block)
                stream.feed(block,audio)
            reader_done.set()

        reader = Thread(target=receive,daemon=True)
        reader.start()
        self.assertTrue(local_started.wait(1))
        self.assertTrue(reader_done.wait(1))
        self.assertFalse(stream.job.future.done())
        worker = Thread(target=lambda: result.append(fallback.recognize(pcm_wav(audio),quiet_wake=True,prepared=stream)),daemon=True)
        worker.start()
        self.assertTrue(cloud_started.wait(1))
        local_release.set()
        worker.join(2)
        reader.join(2)
        self.assertEqual(result,["подробно расскажи как образуются облака"])
        self.assertTrue(stream.used)
        fallback.prepared_candidate.assert_called_once()
        reserve.assert_not_called()

    def test_async_invalidated_prefix_never_reused_and_model_has_one_owner(self):
        pcm = b"\x01\x00" * RATE
        pause = bytes(STREAM_PREPARE_PAUSE_BYTES)
        local_started, local_release, cloud_started = Event(), Event(), Event()
        self.addCleanup(local_release.set)
        cancelled_state, result = [], []

        def candidate(wav, *, cancelled, remember):
            local_started.set()
            local_release.wait(2)
            cancelled_state.append(cancelled())
            return "посторонний текст",True,False

        def primary(wav):
            cloud_started.set()
            return "полная реплика"

        def reserve(wav, followup=False):
            self.assertTrue(local_release.is_set())
            self.assertEqual(cancelled_state,[True])
            return "полная реплика"

        fallback = TranscriptionFallback(primary,Mock(side_effect=reserve),check_quiet_speech=True,
                                         quiet_candidate=Mock(),prepared_candidate=Mock(side_effect=candidate))
        stream = fallback.prepare_stream("quiet_wake",pcm_wav)
        audio = bytearray()
        for block in (pcm,pause):
            audio.extend(block)
            stream.feed(block,audio)
        self.assertTrue(local_started.wait(1))
        audio.extend(pcm)
        stream.feed(pcm,audio)
        stream.start_final(audio)
        self.assertIsNone(stream.job)
        worker = Thread(target=lambda: result.append(fallback.recognize(pcm_wav(audio),quiet_wake=True,prepared=stream)),daemon=True)
        worker.start()
        self.assertTrue(cloud_started.wait(1))
        local_release.set()
        worker.join(2)
        self.assertEqual(result,["полная реплика"])
        fallback.prepared_candidate.assert_called_once()
        fallback.reserve.assert_called_once_with(pcm_wav(audio),followup=True)

    def test_async_long_cloud_unavailable_rechecks_exact_prefix(self):
        pcm = b"\x01\x00" * (5 * RATE + RATE // 3)
        pause = bytes(STREAM_PREPARE_PAUSE_BYTES)
        tail = bytes(3 * RATE * 2)
        sample = "подробно расскажи как образуются облака"
        verifier = Mock(return_value=(sample,True,False))
        def candidate(wav, *, cancelled, remember):
            remember(verifier)
            return sample,False,True
        autonomous = Mock()
        fallback = TranscriptionFallback(Mock(side_effect=RequestError(504,"stt_cloud_failed")),Mock(),
                                         check_quiet_speech=True,quiet_candidate=autonomous,prepared_candidate=candidate)
        stream = fallback.prepare_stream("quiet_wake",pcm_wav)
        audio = bytearray()
        for block in (pcm,pause,tail):
            audio.extend(block)
            stream.feed(block,audio)
        self.assertEqual(fallback.recognize(pcm_wav(audio),quiet_wake=True,prepared=stream),sample)
        verifier.assert_called_once_with()
        autonomous.assert_not_called()
        fallback.reserve.assert_not_called()

    def test_strict_full_fallback_recovers_same_long_text_after_cloud_mismatch(self):
        pcm = b"\x01\x00" * (5 * RATE + RATE // 3)
        pause = bytes(STREAM_PREPARE_PAUSE_BYTES)
        tail = bytes(RATE * 2)
        sample = "подробно объясни как работает компас почему стрелка указывает на север"
        for cloud in ("посторонний текст", ""):
            autonomous = Mock(return_value=(sample,True,False))
            fallback = TranscriptionFallback(Mock(return_value=cloud),Mock(),check_quiet_speech=True,
                                             quiet_candidate=autonomous,prepared_candidate=Mock(return_value=(sample,False,True)))
            stream = fallback.prepare_stream("quiet_wake",pcm_wav)
            audio = bytearray()
            for block in (pcm,pause,tail):
                audio.extend(block)
                stream.feed(block,audio)
            trace = {}
            self.assertEqual(fallback.recognize(pcm_wav(audio),quiet_wake=True,prepared=stream,trace=trace),sample)
            autonomous.assert_called_once_with(pcm_wav(audio))
            self.assertEqual(trace["stt_decision"],"local_confirmed")
            self.assertTrue(trace["stt_candidate_reused"])
            self.assertEqual(trace["stt_primary_status"], "ok" if cloud else "empty")

    def test_strict_prefix_verification_uses_full_zero_tail_once(self):
        pcm = b"\x01\x00" * (5 * RATE + RATE // 3)
        pause = bytes(STREAM_PREPARE_PAUSE_BYTES)
        tail = bytes(RATE)
        sample = "подробно объясни как работает компас почему стрелка указывает на север"
        verifier = Mock(return_value=(sample, True, False))
        def candidate(wav, *, cancelled, remember):
            remember(verifier)
            return sample, False, True
        fallback = TranscriptionFallback(Mock(side_effect=TranscriptionRateLimit("60")),Mock(),
                                         check_quiet_speech=True,quiet_candidate=Mock(),prepared_candidate=candidate)
        stream = fallback.prepare_stream("quiet_wake",pcm_wav)
        audio = bytearray()
        for block in (pcm,pause,tail):
            audio.extend(block)
            stream.feed(block,audio)
        trace = {}
        self.assertEqual(fallback.recognize(pcm_wav(audio),quiet_wake=True,prepared=stream,trace=trace),sample)
        verifier.assert_called_once_with(bytes(audio))
        fallback.quiet_candidate.assert_not_called()
        self.assertEqual(trace["stt_local_passes"][0]["purpose"],"autonomous_verify_full")
        verifier.reset_mock(return_value=True)
        verifier.return_value = sample, False, True
        fallback.quiet_candidate.return_value = sample, True, False
        stream = fallback.prepare_stream("quiet_wake",pcm_wav)
        audio = bytearray()
        for block in (pcm,pause,tail):
            audio.extend(block)
            stream.feed(block,audio)
        self.assertEqual(fallback.recognize(pcm_wav(audio),quiet_wake=True,prepared=stream),"")
        verifier.assert_called_once_with(bytes(audio))
        fallback.quiet_candidate.assert_not_called()

    def test_isolated_tail_requires_exact_cloud_and_full_fallback_on_added_words(self):
        sample = "расскажи подробно как возникают морские приливы и отливы"
        pcm = b"\x01\x00" * (5 * RATE + RATE // 3)
        pause = bytes(STREAM_PREPARE_PAUSE_BYTES)
        silence = bytes(RATE * 2 // 2)
        burst = b"\x32\x00" * (RATE // 100)
        tail = bytes(RATE * 2 // 10)
        for cloud,expected,full_calls in ((sample,sample,0),(sample+" завтра",sample+" завтра",1)):
            reserve = Mock(return_value=cloud)
            fallback = TranscriptionFallback(Mock(return_value=cloud),reserve,check_quiet_speech=True,
                                             quiet_candidate=Mock(),prepared_candidate=Mock(return_value=(sample,False,True)))
            stream = fallback.prepare_stream("quiet_wake",pcm_wav)
            audio = bytearray()
            for block in (pcm,pause,silence,burst,tail):
                audio.extend(block)
                stream.feed(block,audio)
            self.assertIsNotNone(stream.isolated_tail_start)
            self.assertIsNone(stream.finish(wait=True))
            trace = {}
            self.assertEqual(fallback.recognize(pcm_wav(audio),quiet_wake=True,prepared=stream,trace=trace),expected)
            self.assertEqual(reserve.call_count,full_calls)
            self.assertEqual(trace["stt_decision"],"cloud_isolated_tail" if not full_calls else "cloud_corroborated")

    def test_completed_long_prefix_only_supports_full_decode_when_cloud_unavailable(self):
        sample = "расскажи подробно как возникают морские приливы и отливы"
        pcm = b"\x01\x00" * (5 * RATE + RATE // 3)
        pause = bytes(STREAM_PREPARE_PAUSE_BYTES)
        for continuation in (b"\xe8\x03" * (RATE // 10),
                             bytes(RATE) + b"\x32\x00" * (RATE // 100)):
            for full in ((sample, True, False), (sample + " завтра", True, False), (sample, False, True)):
                verifier = Mock(return_value=full)
                def candidate(wav, *, cancelled, remember):
                    remember(verifier)
                    return sample, False, True
                fallback = TranscriptionFallback(Mock(side_effect=TranscriptionRateLimit("60")),Mock(),
                                                 check_quiet_speech=True,quiet_candidate=Mock(),prepared_candidate=candidate)
                stream = fallback.prepare_stream("quiet_wake",pcm_wav)
                audio = bytearray()
                for block in (pcm,pause):
                    audio.extend(block)
                    stream.feed(block,audio)
                stream.job.result(True, 1)
                for block in (continuation,bytes(RATE * 2 // 10)):
                    audio.extend(block)
                    stream.feed(block,audio)
                trace = {}
                expected = full[0] if full[1] else ""
                self.assertEqual(fallback.recognize(pcm_wav(audio),quiet_wake=True,prepared=stream,trace=trace),expected)
                verifier.assert_called_once_with(bytes(audio),resumed=True)
                fallback.quiet_candidate.assert_not_called()
                self.assertEqual(trace["stt_local_passes"][0]["purpose"],"autonomous_resumed")

    def test_running_cancelled_long_prefix_is_awaited_before_full_local_decode(self):
        sample = "расскажи подробно как возникают морские приливы и отливы"
        pcm = b"\x01\x00" * (5 * RATE + RATE // 3)
        pause = bytes(STREAM_PREPARE_PAUSE_BYTES)
        continuation = b"\xe8\x03" * (RATE // 10)
        entered, release, cloud_called = Event(), Event(), Event()
        self.addCleanup(release.set)
        verifier = Mock(return_value=(sample, True, False))
        def candidate(wav, *, cancelled, remember):
            entered.set()
            release.wait(1)
            self.assertTrue(cancelled())
            remember(verifier)
            return sample, False, True
        def primary(wav):
            cloud_called.set()
            raise TranscriptionRateLimit("60")
        fallback = TranscriptionFallback(primary,Mock(),check_quiet_speech=True,quiet_candidate=Mock(),
                                         prepared_candidate=candidate)
        stream = fallback.prepare_stream("quiet_wake",pcm_wav)
        audio = bytearray()
        for block in (pcm,pause):
            audio.extend(block)
            stream.feed(block,audio)
        self.assertTrue(entered.wait(1))
        audio.extend(continuation)
        stream.feed(continuation,audio)
        self.assertIsNone(stream.job)
        stream.start_final(audio)
        self.assertIsNone(stream.job)
        result = []
        worker = Thread(target=lambda: result.append(fallback.recognize(pcm_wav(audio),quiet_wake=True,prepared=stream)),daemon=True)
        worker.start()
        self.assertTrue(cloud_called.wait(1))
        release.set()
        worker.join(2)
        self.assertEqual(result,[sample])
        verifier.assert_called_once_with(bytes(audio),resumed=True)
        fallback.quiet_candidate.assert_not_called()

    def test_isolated_tail_rejects_resumed_speech_and_multiple_bursts(self):
        pcm = b"\x01\x00" * (5 * RATE + RATE // 3)
        pause = bytes(STREAM_PREPARE_PAUSE_BYTES)
        silence = bytes(RATE * 2 // 2)
        burst = b"\x32\x00" * (RATE // 100)
        for continuation in (b"\x32\x00" * (RATE * 30 // 1000),
                             burst + bytes(RATE * 2 // 10) + burst,
                             burst + b"\xe8\x03" * (RATE // 10)):
            fallback = TranscriptionFallback(Mock(),Mock(),quiet_candidate=Mock(),
                                             prepared_candidate=Mock(return_value=("подробно расскажи как образуются облака",False,True)))
            stream = fallback.prepare_stream("quiet_wake",pcm_wav)
            audio = bytearray()
            for block in (pcm,pause,silence,continuation,bytes(RATE * 2 // 10)):
                audio.extend(block)
                stream.feed(block,audio)
            self.assertIsNone(stream.isolated_tail_start)
            self.assertIsNone(stream.finish(wait=True,corroborate=True))

        # Отдельные HTTP-блоки не превращают несколько коротких звуков в один.
        fallback = TranscriptionFallback(Mock(),Mock(),quiet_candidate=Mock(),
                                         prepared_candidate=Mock(return_value=("подробно расскажи как образуются облака",False,True)))
        stream = fallback.prepare_stream("quiet_wake",pcm_wav)
        audio = bytearray()
        for block in (pcm,pause,silence,burst):
            audio.extend(block)
            stream.feed(block,audio)
        self.assertIsNotNone(stream.isolated_tail_start)
        for block in (bytes(RATE * 2 // 10),burst,bytes(RATE * 2 // 10)):
            audio.extend(block)
            stream.feed(block,audio)
        self.assertIsNone(stream.isolated_tail_start)
        self.assertIsNone(stream.finish(wait=True,corroborate=True))

    def test_exact_long_race_returns_verified_local_before_cloud(self):
        pcm = b"\x01\x00" * (5 * RATE + 1)
        sample = "подробно расскажи как образуются облака и выпадает дождь"
        cloud_started, cloud_release, verify_started, verify_release = Event(), Event(), Event(), Event()
        self.addCleanup(cloud_release.set)
        self.addCleanup(verify_release.set)
        results = []

        def verify():
            verify_started.set()
            verify_release.wait(2)
            return sample,True,False

        def candidate(wav, *, cancelled, remember):
            remember(verify)
            return sample,False,True

        def primary(wav):
            cloud_started.set()
            cloud_release.wait(2)
            return sample

        fallback = TranscriptionFallback(primary,Mock(),check_quiet_speech=True,quiet_candidate=Mock(),
                                         prepared_candidate=Mock(side_effect=candidate))
        stream = fallback.prepare_stream("quiet_wake",pcm_wav)
        stream.feed(pcm,pcm)
        stream.start_final(pcm)
        trace = {}
        worker = Thread(target=lambda: results.append(fallback.recognize(pcm_wav(pcm),quiet_wake=True,prepared=stream,trace=trace)),daemon=True)
        worker.start()
        self.assertTrue(cloud_started.wait(1))
        self.assertTrue(verify_started.wait(1))
        verify_release.set()
        worker.join(1)
        self.assertEqual(results,[sample])
        self.assertFalse(cloud_release.is_set())
        self.assertEqual(trace["stt_race"],"local")
        fallback.quiet_candidate.assert_not_called()
        fallback.prepared_candidate.assert_called_once()
        cloud_release.set()

    def test_exact_long_race_cloud_wins_without_waiting_for_second_pass(self):
        pcm = b"\x01\x00" * (5 * RATE + 1)
        sample = "подробно расскажи как образуются облака и выпадает дождь"
        verify_started, verify_release = Event(), Event()
        self.addCleanup(verify_release.set)

        def verify():
            verify_started.set()
            verify_release.wait(2)
            return sample,True,False

        def candidate(wav, *, cancelled, remember):
            remember(verify)
            return sample,False,True

        def primary(wav):
            self.assertTrue(verify_started.wait(1))
            return sample

        fallback = TranscriptionFallback(primary,Mock(),check_quiet_speech=True,quiet_candidate=Mock(),
                                         prepared_candidate=Mock(side_effect=candidate))
        stream = fallback.prepare_stream("quiet_wake",pcm_wav)
        stream.feed(pcm,pcm)
        stream.start_final(pcm)
        trace = {}
        self.assertEqual(fallback.recognize(pcm_wav(pcm),quiet_wake=True,prepared=stream,trace=trace),sample)
        self.assertFalse(verify_release.is_set())
        self.assertEqual(trace["stt_race"],"cloud")
        self.assertTrue(stream.jobs[-1].cancelled.is_set())
        fallback.quiet_candidate.assert_not_called()
        verify_release.set()
        stream.jobs[-1].future.result(timeout=1)

    def test_async_pending_timeout_does_not_duplicate_local_inference(self):
        local_started, local_release = Event(), Event()
        self.addCleanup(local_release.set)
        pcm = b"\x01\x00" * RATE
        pause = bytes(STREAM_PREPARE_PAUSE_BYTES)

        def candidate(wav, *, cancelled, remember):
            local_started.set()
            local_release.wait(2)
            return "локальная реплика",False,True

        fallback = TranscriptionFallback(Mock(return_value="локальная реплика"), Mock(),
                                         check_quiet_speech=True, quiet_candidate=Mock(), prepared_candidate=candidate)
        stream = fallback.prepare_stream("quiet_wake",pcm_wav)
        audio = bytearray()
        for block in (pcm,pause):
            audio.extend(block)
            stream.feed(block,audio)
        self.assertTrue(local_started.wait(1))
        with patch("voice_cloud.PREPARE_WAIT_SECONDS", .02):
            with self.assertRaisesRegex(RequestError,"stt_busy"):
                fallback.recognize(pcm_wav(audio),quiet_wake=True,prepared=stream)
        stream.cancel()
        local_release.set()
        stream.job.future.result(timeout=1)
        fallback.reserve.assert_not_called()
        fallback.quiet_candidate.assert_not_called()

    def test_confident_quiet_candidate_avoids_cloud_and_uncertain_one_is_reused(self):
        wav = b"example wav"
        primary = Mock(return_value="который сейчас час")
        reserve = Mock()
        candidate = Mock(side_effect=[("который час", True, False), ("", True, False), ("который час", False, False)])
        transcription = TranscriptionFallback(primary, reserve, check_quiet_speech=True, quiet_candidate=candidate)
        self.assertEqual(transcription.recognize(wav, quiet_wake=True), "который час")
        self.assertEqual(transcription.recognize(wav, followup=True), "")
        primary.assert_not_called()
        self.assertEqual(transcription.recognize(wav, quiet_wake=True), "который сейчас час")
        primary.assert_called_once_with(wav)
        reserve.assert_not_called()

    def test_quiet_candidate_discards_isolated_fragments(self):
        primary = Mock(return_value="а")
        candidate = Mock(side_effect=[("на", False, False), ("А?", True, False)])
        transcription = TranscriptionFallback(primary, Mock(), check_quiet_speech=True, quiet_candidate=candidate)
        self.assertEqual(transcription.recognize(b"wood creak", quiet_wake=True), "")
        self.assertEqual(transcription.recognize(b"wood creak", followup=True), "")
        primary.assert_not_called()

    def test_quiet_gain_retry_needs_independent_confirmation(self):
        primary = Mock(side_effect=["включи музыку", "продолжение следует", RequestError(504, "stt_cloud_failed")])
        candidate = Mock(return_value=("включить музыка", False, True))
        transcription = TranscriptionFallback(primary, Mock(), check_quiet_speech=True, quiet_candidate=candidate)
        self.assertEqual(transcription.recognize(b"quiet command", quiet_wake=True), "включи музыку")
        self.assertEqual(transcription.recognize(b"noise", quiet_wake=True), "")
        self.assertEqual(transcription.recognize(b"noise", followup=True), "")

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
            gigaam.return_value.recognize_candidate.return_value = None, False, False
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

    def test_gateway_loads_optional_vosk_only_for_independent_long_check(self):
        config = {
            "listen": {"cert": "cert.pem", "key": "key.pem"},
            "llm_backend": "local", "llama_url": "http://127.0.0.1:8080/v1/chat/completions",
            "llama_model": "local", "stt_backend": "groq",
            "cloud_stt_fallback": "gigaam", "gigaam_model": "gigaam",
            "cloud_stt_corroboration": "vosk", "vosk_model": "vosk-small",
            "tts_backend": "piper", "piper": {"female": "female.onnx", "male": "male.onnx"},
        }
        vosk = Mock()
        with (TemporaryDirectory() as directory, patch("voice_gateway.ssl.SSLContext"),
              patch("voice_gateway.PiperSynthesizer"), patch("voice_gateway.VoiceServer") as server_factory,
              patch("voice_gateway.GroqTranscription"), patch("voice_asr.GigaAm"),
              patch.dict("sys.modules", {"vosk":vosk}), patch("builtins.print")):
            path = Path(directory) / "voice.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            main(path)
            vosk.Model.assert_called_once_with(str(path.parent / "vosk-small"))
            vosk.KaldiRecognizer.assert_not_called()
            server = server_factory.return_value.__enter__.return_value
            self.assertIsNone(server.recognizer_factory)
            self.assertIsNotNone(server.cloud_stt.independent_candidate)
            config["cloud_stt_corroboration"] = "other"
            path.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaisesRegex(ValueError,"cloud_stt_corroboration"):
                main(path)


if __name__ == "__main__":
    unittest.main()
