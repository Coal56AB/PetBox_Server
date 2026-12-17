"""Подключение облачного распознавания, модели и синтеза к голосовому шлюзу."""

from array import array
from datetime import timezone
from email.utils import parsedate_to_datetime
import http.client
import io
import json
import os
import re
import secrets
import sys
from threading import Lock
import time
import wave
from urllib.parse import urlsplit

import petbox_shared  # Настраивает импорт общих модулей PetBox.
from Messages.message_server import RequestError, WAV_FRAMES, WAV_RATE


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


class TranscriptionFallback:
    def __init__(self, primary, reserve, *, check_quiet_speech=False, local_barge=False, quiet_candidate=None):
        self.primary = primary
        self.reserve = reserve
        self.check_quiet_speech = check_quiet_speech
        self.local_barge = local_barge
        self.quiet_candidate = quiet_candidate
        self.lock = Lock()
        self.retry_at = 0

    def recognize(self, wav, *, followup=False, quiet_wake=False, barge=False):
        if barge and self.local_barge:
            try:
                # На записи перебивания CTC сохраняет реплику без догадки по остатку ответа.
                return self.reserve(wav, followup=True)
            except (OSError, RuntimeError):
                pass
        candidate = None
        if self.quiet_candidate is not None and (quiet_wake or followup):
            try:
                candidate, confident = self.quiet_candidate(wav)
                # Частица или предлог в тихом окне не образуют самостоятельный запрос.
                if candidate and candidate.casefold().strip(" .!?,") in QUIET_INCOMPLETE_WORDS:
                    return ""
                if confident:
                    return candidate
            except (OSError, RuntimeError):
                pass
        with self.lock:
            use_primary = time.monotonic() >= self.retry_at
        if use_primary:
            try:
                transcript = self.primary(wav)
            except TranscriptionRateLimit as error:
                with self.lock:
                    self.retry_at = max(self.retry_at, error.retry_at)
            except RequestError as error:
                if error.status not in (502, 504) or str(error) != "stt_cloud_failed":
                    raise
            else:
                if transcript and self.check_quiet_speech and (quiet_wake or followup):
                    # В паузах диалога Whisper иногда достраивает бытовой шум до реплики.
                    if transcript.casefold().strip(" .!?,") in QUIET_INCOMPLETE_WORDS:
                        return ""
                    local = candidate if candidate is not None else self.reserve(wav, followup=True)
                    local = local.casefold().replace("ё", "е")
                    words = set(re.findall(r"[а-яa-z0-9]{3,}", local))
                    primary = transcript.casefold().replace("ё", "е")
                    if not (local and (primary == local or words.intersection(re.findall(r"[а-яa-z0-9]{3,}", primary)))):
                        return ""
                return transcript
        if candidate is not None:
            return candidate
        if followup or (barge and self.local_barge):
            return self.reserve(wav, followup=True)
        return self.reserve(wav)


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
                raise RequestError(502, error)
        except TimeoutError:
            raise RequestError(504, error) from None
        except (OSError, http.client.HTTPException):
            raise RequestError(502, error) from None
        finally:
            connection.close()

    def recognize(self, wav):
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

    def search(self, query, history=()):
        prompt = [
            {"role": "developer", "content": "Ответь по-русски кратко, за 1–3 законченных предложения. "
             "Опирайся на найденные источники. Если данных недостаточно, скажи об этом или уточни тему. "
             "Ответ будет озвучен. Не включай в текст URL, служебные метки и разметку."},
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
