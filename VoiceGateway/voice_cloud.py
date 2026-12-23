"""Подключение облачного распознавания, модели и синтеза к голосовому шлюзу."""

from array import array
from concurrent.futures import FIRST_COMPLETED, Future, wait as wait_futures
from datetime import timezone
from email.utils import parsedate_to_datetime
import http.client
import io
import json
import os
import re
import secrets
import sys
from threading import Lock, Thread
import time
import wave
from urllib.parse import urlsplit

import petbox_shared  # Настраивает импорт общих модулей PetBox.
from Messages.message_server import RequestError, WAV_FRAMES, WAV_RATE
from voice_reply import AudioTooLong
from voice_asr import (FAST_SPEECH_SAMPLES, FRAME_BYTES, LONG_CANDIDATE_SAMPLES, LONG_SENTENCE_WORDS, PREPARE_WAIT_SECONDS,
                       PreparationJob, PreparedSpeech)


HOST = "api.openai.com"
PCM_RATE = 24000
MAX_AUDIO_SECONDS = 20
MAX_TEXT_BYTES = 16_384
TIMEOUT_SECONDS = 3
TRANSCRIPTION_TIMEOUT_SECONDS = 5
STT_DEFAULT_RETRY_SECONDS = 60
STT_MAX_RETRY_SECONDS = 24 * 60 * 60
SEARCH_TIMEOUT_SECONDS = 7
SEARCH_RESPONSE_BYTES = 48_000


class ResponseSocket:
    reading_headers = False

    def getresponse(self):
        self.reading_headers = True
        try:
            return super().getresponse()
        finally:
            self.reading_headers = False

    def close(self):
        # getresponse может закрыть сокет при Connection: close до чтения тела.
        if not self.reading_headers:
            super().close()


class CloudConnection(ResponseSocket, http.client.HTTPSConnection):
    pass


class TranscriptionRateLimit(RequestError):
    def __init__(self, header):
        super().__init__(502, "stt_cloud_failed")
        try:
            if header.isascii() and header.isdecimal():
                delay = int(header)
            else:
                date = parsedate_to_datetime(header)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                delay = date.timestamp() - time.time()
        except (AttributeError, OSError, OverflowError, TypeError, ValueError):
            delay = STT_DEFAULT_RETRY_SECONDS
        self.retry_at = time.monotonic() + min(STT_MAX_RETRY_SECONDS, max(1, delay))


QUIET_INCOMPLETE_WORDS = frozenset({"а", "и", "но", "ну", "э", "эм", "м", "мм", "о",
                                    "в", "на", "из", "до", "за", "над", "под", "от", "к", "у", "с"})


def corroborates_quiet_speech(local, primary):
    local = local.casefold().replace("ё", "е")
    primary = primary.casefold().replace("ё", "е")
    if not local:
        return False
    if local == primary:
        return True
    local_words = set(re.findall(r"[а-яa-z0-9]{3,}", local))
    primary_words = set(re.findall(r"[а-яa-z0-9]{3,}", primary))
    if local_words.intersection(primary_words):
        return True
    # Различие окончаний совпавших русских слов не отвергает подтверждённую реплику.
    for left in local_words:
        for right in primary_words:
            if re.fullmatch(r"[а-я]{5,}", left) and re.fullmatch(r"[а-я]{5,}", right):
                common = len(os.path.commonprefix((left, right)))
                if common >= 5 and max(len(left), len(right)) - common <= 3:
                    return True
    return False


def corroborates_isolated_tail(local, primary):
    words = re.findall(r"[а-яa-z0-9]+", local.casefold().replace("ё", "е"))
    heard = re.findall(r"[а-яa-z0-9]+", primary.casefold().replace("ё", "е"))
    return words == heard and sum(len(word) >= 3 for word in words) >= LONG_SENTENCE_WORDS


def corroborates_independent_long(local, independent, confidence):
    words = re.findall(r"[а-яa-z0-9]+", local.casefold().replace("ё", "е"))
    heard = re.findall(r"[а-яa-z0-9]+", independent.casefold().replace("ё", "е"))
    if not confidence >= .75 or len(words) != len(heard):
        return False
    exact = sum(left == right and len(left) >= 3 for left, right in zip(words, heard))
    differences = [(left, right) for left, right in zip(words, heard) if left != right]
    if exact < LONG_SENTENCE_WORDS or len(differences) > 1:
        return False
    if not differences:
        return True
    left, right = differences[0]
    common = len(os.path.commonprefix((left, right)))
    return (re.fullmatch(r"[а-я]{5,}", left) is not None and re.fullmatch(r"[а-я]{5,}", right) is not None and
            common >= 5 and max(len(left), len(right)) - common <= 3)


class TranscriptionFallback:
    def __init__(self, primary, reserve, *, check_quiet_speech=False, local_barge=False, quiet_candidate=None,
                 prepared_candidate=None, independent_candidate=None):
        self.primary = primary
        self.reserve = reserve
        self.check_quiet_speech = check_quiet_speech
        self.local_barge = local_barge
        self.quiet_candidate = quiet_candidate
        self.prepared_candidate = prepared_candidate
        self.independent_candidate = independent_candidate
        self.lock = Lock()
        self.prepare_lock = Lock()
        self.primary_lock = Lock()
        self.retry_at = 0

    def prepare_stream(self, entry, wav_from_pcm):
        barge = entry == "barge" and self.local_barge
        if not barge and (entry not in ("quiet_wake", "button", "followup") or self.quiet_candidate is None):
            return None

        def prepare(pcm, cancelled, remember):
            if cancelled():
                return None
            wav = wav_from_pcm(pcm)
            if barge:
                text = self.reserve(wav, followup=True)
                return text, len(text.split()) >= 2, False
            if self.prepared_candidate is not None:
                return self.prepared_candidate(wav, cancelled=cancelled, remember=remember)
            return self.quiet_candidate(wav)

        def submit(audio, size):
            # Один работающий проход на профиль, без очереди и ожидания в сетевом потоке.
            if not self.prepare_lock.acquire(blocking=False):
                return None
            try:
                return PreparationJob(bytes(memoryview(audio)[:size]), prepare, self.prepare_lock)
            except BaseException:
                self.prepare_lock.release()
                raise

        return PreparedSpeech(None, FAST_SPEECH_SAMPLES if barge else LONG_CANDIDATE_SAMPLES,
                              submit=submit, wav_from_pcm=wav_from_pcm)

    def local(self, recognize, *args, **kwargs):
        with self.prepare_lock:
            return recognize(*args, **kwargs)

    def local_after_prepare(self, recognize, *args, **kwargs):
        if not self.prepare_lock.acquire(timeout=PREPARE_WAIT_SECONDS):
            raise RequestError(503, "stt_busy")
        try:
            return recognize(*args, **kwargs)
        finally:
            self.prepare_lock.release()

    @staticmethod
    def note(trace, **fields):
        if trace is not None:
            trace.update(fields)

    def primary_result(self, wav, trace=None):
        with self.lock:
            use_primary = time.monotonic() >= self.retry_at
        if use_primary:
            if not self.primary_lock.acquire(blocking=False):
                self.note(trace, stt_primary_status="busy", stt_primary_ms=0)
                return None
            started = time.monotonic()
            try:
                result = self.primary(wav)
                self.note(trace, stt_primary_status="ok" if result else "empty")
                return result
            except TranscriptionRateLimit as error:
                self.note(trace, stt_primary_status="rate_limit")
                with self.lock:
                    self.retry_at = max(self.retry_at, error.retry_at)
            except RequestError as error:
                self.note(trace, stt_primary_status=str(error), stt_primary_http=error.status)
                if error.status not in (502, 504) or str(error) != "stt_cloud_failed":
                    raise
            finally:
                self.note(trace, stt_primary_ms=round((time.monotonic() - started) * 1000))
                self.primary_lock.release()
        else:
            self.note(trace, stt_primary_status="cooldown", stt_primary_ms=0)
        return None

    def traced_local(self, trace, purpose, recognize, *args, **kwargs):
        started = time.monotonic()
        try:
            return self.local_after_prepare(recognize, *args, **kwargs)
        finally:
            if trace is not None:
                trace.setdefault("stt_local_passes", []).append({"purpose": purpose,
                    "ms": round((time.monotonic() - started) * 1000)})

    def note_candidate(self, trace, prepared, candidate):
        raw = prepared.last_result
        self.note(trace, stt_candidate_reused=candidate is not None,
                  stt_candidate_confident=raw[1] if raw is not None else None,
                  stt_candidate_needs_corroboration=raw[2] if raw is not None else None)

    @staticmethod
    def complete_candidate(candidate):
        if candidate is None:
            return None
        text, confident, _ = candidate
        if text and text.casefold().strip(" .!?,") in QUIET_INCOMPLETE_WORDS:
            return ""
        return text if confident else None

    def autonomous_long(self, wav, prepared, candidate, trace):
        if prepared.job is None or prepared.isolated_tail_start is not None:
            return None
        if prepared.prepared_size <= FAST_SPEECH_SAMPLES * FRAME_BYTES:
            return None
        if candidate is None or not candidate[0]:
            return candidate
        if prepared.job.verification is not None:
            verification, prepared.job.verification = prepared.job.verification, None
            if prepared.prepared_size < prepared.size <= LONG_CANDIDATE_SAMPLES * FRAME_BYTES:
                with wave.open(io.BytesIO(wav), "rb") as recording:
                    full_pcm = recording.readframes(recording.getnframes())
                checked = self.traced_local(trace, "autonomous_verify_full", verification, full_pcm)
                prepared.full_result = checked
                # Проверка уже выполнила полный усиленный и при необходимости исходный проход.
                return checked if checked[0] == candidate[0] or not checked[1] else candidate
            else:
                checked = self.traced_local(trace, "autonomous_verify", verification)
            if checked[1]:
                return checked
        if prepared.prepared_size != prepared.size and prepared.size <= LONG_CANDIDATE_SAMPLES * FRAME_BYTES:
            checked = self.traced_local(trace, "autonomous_full", self.quiet_candidate, wav)
            prepared.full_result = checked
            if checked[0] == candidate[0] and checked[1]:
                return checked
        return candidate

    def autonomous_extended(self, wav, prepared, trace):
        if prepared.size > LONG_CANDIDATE_SAMPLES * FRAME_BYTES:
            return None
        for job in reversed(prepared.jobs):
            if ((job.cancelled.is_set() or (job is prepared.job and prepared.isolated_tail_start is not None)) and
                    FAST_SPEECH_SAMPLES * FRAME_BYTES < len(job.pcm) < prepared.size):
                # Отменённый CTC уже владеет моделью. Его результат может пригодиться для полной сверки.
                if not job.future.done():
                    started = time.monotonic()
                    job.result(True, PREPARE_WAIT_SECONDS)
                    prepared.wait_ms += round((time.monotonic() - started) * 1000)
                    if not job.future.done():
                        raise RequestError(503, "stt_busy")
                if job.verification is None:
                    continue
                with wave.open(io.BytesIO(wav), "rb") as recording:
                    full_pcm = recording.readframes(recording.getnframes())
                if full_pcm.startswith(job.pcm):
                    return self.traced_local(trace, "autonomous_resumed", job.verification, full_pcm, resumed=True)
        return None

    def corroborate_long_independently(self, wav, prepared, trace):
        candidate = prepared.full_result
        if (self.independent_candidate is None or candidate is None or not candidate[0] or candidate[1] or
                not FAST_SPEECH_SAMPLES * FRAME_BYTES < prepared.size <= LONG_CANDIDATE_SAMPLES * FRAME_BYTES or
                sum(len(word) >= 3 for word in candidate[0].split()) < LONG_SENTENCE_WORDS):
            return None
        try:
            text, confidence = self.traced_local(trace, "independent_verify", self.independent_candidate, wav)
        except (OSError, RuntimeError, RequestError):
            return None
        if corroborates_independent_long(candidate[0], text, confidence):
            return candidate[0]
        return None

    def race_exact_long(self, wav, prepared, trace):
        """Второй локальный проход нужен лишь при ещё не завершившемся облаке."""
        cloud = Future()

        def request():
            diagnostics = {}
            try:
                cloud.set_result((self.primary_result(wav, diagnostics), diagnostics))
            except Exception as error:
                cloud.set_exception(error)

        Thread(target=request, daemon=True).start()
        wait_futures((cloud, prepared.job.future), return_when=FIRST_COMPLETED)
        if prepared.job.future.done():
            prepared.finish(corroborate=True)
        verification_job = None
        if not cloud.done() and prepared.job.verification is not None and self.prepare_lock.acquire(timeout=.02):
            verification, prepared.job.verification = prepared.job.verification, None
            try:
                verification_job = PreparationJob(prepared.job.pcm, lambda pcm, cancelled, remember:
                                                  None if cancelled() else verification(), self.prepare_lock,
                                                  purpose="verify")
            except BaseException:
                self.prepare_lock.release()
                raise
            prepared.jobs.append(verification_job)
            wait_futures((cloud, verification_job.future), return_when=FIRST_COMPLETED)
            if verification_job.future.done():
                checked = verification_job.result(False)
                if checked is not None and checked[1]:
                    self.note(trace, stt_primary_status="local_won", stt_race="local")
                    return None, checked
        transcript, diagnostics = cloud.result()
        self.note(trace, **diagnostics)
        candidate = prepared.finish(wait=True, corroborate=True, timeout=PREPARE_WAIT_SECONDS)
        if verification_job is not None:
            if transcript and candidate is not None and candidate[0] and corroborates_quiet_speech(candidate[0], transcript):
                verification_job.cancel()
                self.note(trace, stt_race="cloud")
            else:
                checked = verification_job.result(True, PREPARE_WAIT_SECONDS)
                if checked is not None and checked[1]:
                    candidate = checked
        return transcript, candidate

    def recognize_prepared(self, wav, prepared, *, followup=False, quiet_wake=False, barge=False, trace=None):
        if barge and self.local_barge:
            try:
                result = prepared.finish(wait=True, timeout=PREPARE_WAIT_SECONDS)
                self.note_candidate(trace, prepared, result)
                if result is None and prepared.pending():
                    self.note(trace, stt_decision="busy")
                    raise RequestError(503, "stt_busy")
                self.note(trace, stt_decision="barge_prepared" if result is not None else "barge_full")
                return result[0] if result is not None else self.traced_local(trace, "barge", self.reserve, wav, followup=True)
            except (OSError, RuntimeError):
                pass
        ready = prepared.finish()
        text = self.complete_candidate(ready)
        if text is not None:
            self.note_candidate(trace, prepared, ready)
            self.note(trace, stt_decision="local_confident" if text else "local_empty")
            return text

        # Облако обрабатывает запись одновременно с незавершённым локальным проходом.
        if (self.prepared_candidate is not None and prepared.job is not None and prepared.isolated_tail_start is None and
                prepared.prepared_size == prepared.size and prepared.size > FAST_SPEECH_SAMPLES * FRAME_BYTES):
            transcript, candidate = self.race_exact_long(wav,prepared,trace)
        else:
            transcript = self.primary_result(wav, trace)
            candidate = prepared.finish(wait=True, corroborate=True, timeout=PREPARE_WAIT_SECONDS)
        self.note_candidate(trace, prepared, candidate)
        if candidate is None and prepared.pending():
            self.note(trace, stt_decision="busy")
            raise RequestError(503, "stt_busy")
        text = self.complete_candidate(candidate)
        if text is not None:
            self.note(trace, stt_decision="local_confident" if text else "local_empty")
            return text
        if transcript is not None:
            if transcript and self.check_quiet_speech and (quiet_wake or followup):
                if transcript.casefold().strip(" .!?,") in QUIET_INCOMPLETE_WORDS:
                    checked = self.autonomous_long(wav,prepared,candidate,trace)
                    self.note(trace, stt_decision="local_confirmed" if checked is not None and checked[1] else "cloud_incomplete")
                    return checked[0] if checked is not None and checked[1] else ""
                if prepared.isolated_tail_start is not None and candidate is not None:
                    if corroborates_isolated_tail(candidate[0], transcript):
                        self.note(trace, stt_decision="cloud_isolated_tail")
                        return transcript
                    candidate = None
                local = (candidate[0] if candidate is not None and candidate[0] is not None else
                         self.traced_local(trace, "corroboration", self.reserve, wav, followup=True))
                if not corroborates_quiet_speech(local, transcript):
                    checked = self.autonomous_long(wav,prepared,candidate,trace)
                    self.note(trace, stt_decision="local_confirmed" if checked is not None and checked[1] else "cloud_mismatch")
                    return checked[0] if checked is not None and checked[1] else ""
                self.note(trace, stt_decision="cloud_corroborated")
            else:
                if not transcript:
                    checked = self.autonomous_long(wav,prepared,candidate,trace)
                    if checked is not None and checked[1]:
                        self.note(trace, stt_decision="local_confirmed")
                        return checked[0]
                self.note(trace, stt_decision="cloud_result" if transcript else "cloud_empty")
            return transcript

        # При недоступном облаке длинный предварительный текст получает полную локальную проверку.
        if prepared.isolated_tail_start is not None:
            candidate = self.autonomous_extended(wav, prepared, trace)
            if candidate is None:
                candidate = self.traced_local(trace, "autonomous_full", self.quiet_candidate, wav)
            prepared.full_result = candidate
        elif (self.prepared_candidate is not None and prepared.job is not None and
                prepared.prepared_size > FAST_SPEECH_SAMPLES * FRAME_BYTES):
            if candidate is None:
                candidate = prepared.last_result
            if candidate is None:
                candidate = self.traced_local(trace, "autonomous_full", self.quiet_candidate, wav)
                prepared.full_result = candidate
            else:
                if prepared.prepared_size == prepared.size:
                    prepared.full_result = candidate
                candidate = self.autonomous_long(wav,prepared,candidate,trace)
        elif candidate is None and self.quiet_candidate is not None and (quiet_wake or followup):
            candidate = self.autonomous_extended(wav, prepared, trace)
            if candidate is None:
                candidate = self.traced_local(trace, "autonomous", self.quiet_candidate, wav)
            prepared.full_result = candidate
        if candidate is not None and candidate[0] is not None:
            if candidate[2] and (quiet_wake or followup):
                verified = self.corroborate_long_independently(wav, prepared, trace)
                if verified is not None:
                    self.note(trace, stt_decision="local_independent")
                    return verified
            self.note(trace, stt_decision="local_uncertain" if candidate[2] else "local_result")
            return "" if candidate[2] else candidate[0]
        self.note(trace, stt_decision="local_reserve")
        return (self.traced_local(trace, "reserve", self.reserve, wav, followup=True) if followup else
                self.traced_local(trace, "reserve", self.reserve, wav))

    def recognize(self, wav, *, followup=False, quiet_wake=False, barge=False, prepared=None, trace=None):
        if isinstance(prepared, PreparedSpeech):
            transcript = self.recognize_prepared(wav, prepared, followup=followup, quiet_wake=quiet_wake,
                                                 barge=barge, trace=trace)
            # Потоковый резервный проход тоже может принять скрип за отдельную частицу.
            if (quiet_wake or followup) and transcript and transcript.casefold().strip(" .!?,") in QUIET_INCOMPLETE_WORDS:
                self.note(trace, stt_decision="local_incomplete")
                return ""
            return transcript
        if barge and self.local_barge:
            try:
                # На записи перебивания CTC сохраняет реплику без догадки по остатку ответа.
                return prepared[0] if prepared is not None else self.local(self.reserve, wav, followup=True)
            except (OSError, RuntimeError):
                pass
        candidate = None
        needs_corroboration = False
        if self.quiet_candidate is not None and (quiet_wake or followup):
            try:
                candidate, confident, needs_corroboration = prepared if prepared is not None else self.local(self.quiet_candidate, wav)
                # Частица или предлог в тихом окне не образуют самостоятельный запрос.
                if candidate and candidate.casefold().strip(" .!?,") in QUIET_INCOMPLETE_WORDS:
                    return ""
                if confident:
                    return candidate
            except (OSError, RuntimeError):
                pass
        transcript = self.primary_result(wav)
        if transcript is not None:
            if transcript and self.check_quiet_speech and (quiet_wake or followup):
                # В паузах диалога Whisper иногда достраивает бытовой шум до реплики.
                if transcript.casefold().strip(" .!?,") in QUIET_INCOMPLETE_WORDS:
                    return ""
                local = candidate if candidate is not None else self.local(self.reserve, wav, followup=True)
                if not corroborates_quiet_speech(local, transcript):
                    return ""
            return transcript
        if candidate is not None:
            return "" if needs_corroboration else candidate
        if followup or (barge and self.local_barge):
            return self.local(self.reserve, wav, followup=True)
        return self.local(self.reserve, wav)


def resample_pcm(pcm, limit):
    """Два выходных отсчёта соответствуют площади трёх входных на 24 кГц."""
    if not pcm or len(pcm) % 2:
        raise ValueError("invalid PCM")
    if len(pcm) > limit:
        raise RequestError(503, "answer_audio_too_long")
    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    filtered = array("h")
    for i in range(0, len(samples) - 2, 3):
        a, b, c = samples[i:i + 3]
        filtered.extend(((2 * a + b) // 3, (b + 2 * c) // 3))
    if len(samples) % 3 == 2:
        filtered.append((2 * samples[-2] + samples[-1]) // 3)
    if not filtered:
        raise ValueError("empty PCM")
    if sys.byteorder != "little":
        filtered.byteswap()
    payload = io.BytesIO()
    with wave.open(payload, "wb") as wav:
        wav.setparams((1, 2, WAV_RATE, 0, "NONE", "not compressed"))
        wav.writeframes(filtered.tobytes())
    return payload.getvalue(), len(filtered) / WAV_RATE


class TranscriptionApi:
    def __init__(self, config):
        key_env = config.get("key_env", self.default_key_env)
        if not isinstance(key_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env):
            raise ValueError("key_env должен содержать имя переменной окружения")
        self.key = os.getenv(key_env, "")
        if not re.fullmatch(r"[!-~]{1,512}", self.key):
            raise ValueError(f"В окружении отсутствует допустимый ключ {key_env}")

    def post(self, endpoint, payload, content_type, limit, error, timeout=TIMEOUT_SECONDS):
        deadline = time.monotonic() + timeout
        connection = CloudConnection(self.host, timeout=timeout)
        try:
            connection.request("POST", endpoint, payload, {
                "Authorization": "Bearer " + self.key, "Content-Type": content_type,
            })
            sock = connection.sock
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            sock.settimeout(remaining)
            with connection.getresponse() as response:
                if response.status == 429 and error == "stt_cloud_failed":
                    raise TranscriptionRateLimit(response.getheader("Retry-After"))
                if response.status != 200:
                    raise RequestError(502, error)
                data = bytearray()
                while len(data) <= limit:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError
                    sock.settimeout(remaining)
                    chunk = response.read1(min(4096, limit + 1 - len(data)))
                    if not chunk:
                        return bytes(data)
                    data.extend(chunk)
                if endpoint == "/v1/audio/speech":
                    raise AudioTooLong("Ответ облачного синтеза длиннее лимита")
                raise RequestError(502, error)
        except TimeoutError:
            raise RequestError(504, error) from None
        except (OSError, http.client.HTTPException):
            raise RequestError(502, error) from None
        finally:
            connection.close()

    def recognize(self, wav):
        # Цифровая тишина и постоянный уровень не содержат речи. Whisper может достроить их до фразы.
        try:
            with wave.open(io.BytesIO(wav), "rb") as sound:
                samples = array("h")
                samples.frombytes(sound.readframes(sound.getnframes()))
        except (EOFError, wave.Error, ValueError):
            raise RequestError(400, "invalid_audio") from None
        if not samples or min(samples) == max(samples):
            return ""
        boundary = secrets.token_hex(16)
        payload = bytearray()
        for name, value in (("model", self.stt_model), ("language", "ru"), ("response_format", "json")):
            payload.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
        payload.extend(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="speech.wav"\r\n'
                       'Content-Type: audio/wav\r\n\r\n'.encode())
        payload.extend(wav)
        payload.extend(f"\r\n--{boundary}--\r\n".encode())
        raw = self.post(self.transcription_path, bytes(payload), "multipart/form-data; boundary=" + boundary,
                        MAX_TEXT_BYTES, "stt_cloud_failed", TRANSCRIPTION_TIMEOUT_SECONDS)
        try:
            transcript = json.loads(raw)["text"]
            return " ".join(re.findall(r"[а-яёa-z0-9]+", transcript.casefold()))
        except (AttributeError, KeyError, TypeError, ValueError):
            raise RequestError(502, "stt_cloud_failed") from None


class GroqTranscription(TranscriptionApi):
    host = "api.groq.com"
    default_key_env = "GROQ_API_KEY"
    transcription_path = "/openai/v1/audio/transcriptions"

    def __init__(self, config):
        if not isinstance(config, dict):
            raise ValueError("groq_stt должен содержать объект настроек")
        self.stt_model = config.get("model", "whisper-large-v3-turbo")
        if self.stt_model not in ("whisper-large-v3-turbo", "whisper-large-v3"):
            raise ValueError("groq_stt.model должен указывать модель Whisper v3")
        super().__init__(config)


class CloudVoice(TranscriptionApi):
    host = HOST
    default_key_env = "OPENAI_API_KEY"
    transcription_path = "/v1/audio/transcriptions"

    def __init__(self, config):
        super().__init__(config)
        values = {
            "stt_model": "gpt-4o-mini-transcribe", "chat_model": "gpt-4o-mini",
            "tts_model": "gpt-4o-mini-tts", "voice": "coral",
        }
        for field, default in values.items():
            value = config.get(field, default)
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", value):
                raise ValueError(f"Недопустимое значение cloud.{field}")
            setattr(self, field, value)

        self.web_search_model = config.get("web_search_model")
        if self.web_search_model is not None and (not isinstance(self.web_search_model, str) or
                not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", self.web_search_model)):
            raise ValueError("Недопустимое значение cloud.web_search_model")

    def chat(self, prompt, *, timeout=TIMEOUT_SECONDS):
        prompt = dict(prompt, model=self.chat_model)
        prompt.pop("chat_template_kwargs", None)
        prompt["max_completion_tokens"] = prompt.pop("max_tokens")
        return self.post("/v1/chat/completions", json.dumps(prompt).encode(), "application/json",
                         MAX_TEXT_BYTES, "model_cloud_failed",
                         **({"timeout": timeout} if timeout != TIMEOUT_SECONDS else {}))

    def search(self, query, history=(), *, persona=""):
        prompt = [
            {"role": "developer", "content": "Ответь по-русски кратко, за 1–3 законченных предложения. "
             "Опирайся на найденные источники. Если данных недостаточно, скажи об этом или уточни тему. "
             "Ответ будет озвучен. Не включай в текст URL, служебные метки и разметку. " + persona},
        ]
        for question, answer in history[-2:]:
            prompt.extend(({"role": "user", "content": question}, {"role": "assistant", "content": answer}))
        prompt.append({"role": "user", "content": query})
        payload = {
            "model": self.web_search_model, "input": prompt, "store": False,
            "tools": [{"type": "web_search"}], "tool_choice": "required", "max_output_tokens": 550,
        }
        raw = self.post("/v1/responses", json.dumps(payload).encode(), "application/json",
                        SEARCH_RESPONSE_BYTES, "web_search_failed", SEARCH_TIMEOUT_SECONDS)
        try:
            result = json.loads(raw)
            if result["status"] != "completed":
                raise ValueError
            parts, sources = [], {}
            for item in result["output"]:
                if item["type"] != "message" or item.get("role") != "assistant":
                    continue
                for part in item["content"]:
                    if part["type"] != "output_text":
                        continue
                    parts.append(part["text"])
                    for citation in part.get("annotations", ()):
                        if citation.get("type") == "url_citation":
                            url, title = citation.get("url"), citation.get("title")
                            if isinstance(url, str) and len(url) <= 2048 and isinstance(title, str):
                                parsed = urlsplit(url)
                                if parsed.scheme in ("https", "http") and parsed.hostname and not parsed.username:
                                    sources.setdefault(url, title.strip()[:160] or parsed.hostname)
            answer = " ".join(" ".join(parts).split())
            if not answer:
                raise ValueError
            return answer, [{"url": url, "title": title} for url, title in list(sources.items())[:8]]
        except (AttributeError, KeyError, TypeError, ValueError):
            raise RequestError(502, "web_search_failed") from None

    def synthesize(self, text, *, max_seconds=MAX_AUDIO_SECONDS):
        if type(max_seconds) is not int or not 0 < max_seconds <= WAV_FRAMES // WAV_RATE:
            raise ValueError("invalid PCM duration limit")
        limit = PCM_RATE * max_seconds * 2
        payload = json.dumps({
            "model": self.tts_model, "voice": self.voice, "input": text, "response_format": "pcm",
        }).encode()
        pcm = self.post("/v1/audio/speech", payload, "application/json", limit, "tts_failed")
        try:
            return resample_pcm(pcm, limit)
        except ValueError:
            raise RequestError(502, "tts_failed") from None
