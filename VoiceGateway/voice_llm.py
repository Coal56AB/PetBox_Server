"""Подключение голосового диалога к совместимым с Chat Completions API."""

from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
import http.client
import json
import math
import os
import re
import ssl
import threading
import time
from typing import Optional
from urllib.parse import urlsplit
from uuid import uuid4

import petbox_shared  # Настраивает импорт общих модулей PetBox.
from Messages.message_server import RequestError
from voice_cloud import CloudConnection
from voice_music import is_action_request, model_result


MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:-]{0,127}")
PROVIDER_ID = re.compile(r"[a-z][a-z0-9_-]{0,39}")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,79}")
RESPONSE_BYTES = 16_384
RATE_HEADERS = ("limit-requests", "remaining-requests", "limit-tokens", "remaining-tokens")
ENTRY_FIELDS = {"provider", "url", "model", "key_env", "free", "timeout", "reasoning_effort", "ca_file"}
GIGACHAT_URL = "https://api.giga.chat/v1/chat/completions"


class GigaChatAuth:
    """Ключ физлица используется только для обмена на краткоживущий токен."""

    def __init__(self, path):
        self.context = ssl.create_default_context(cafile=path)
        self.lock = threading.Lock()
        self.token = ""
        self.expires = 0

    def access_token(self, key, deadline, attempt):
        if not self.lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise TimeoutError
        try:
            if self.expires > time.time() + 30:
                return self.token
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            connection = CloudConnection("ngw.devices.sberbank.ru", 9443, timeout=remaining, context=self.context)
            try:
                connection.request("POST", "/api/v2/oauth", "scope=GIGACHAT_API_PERS", {
                    "Authorization": "Basic " + key, "RqUID": str(uuid4()),
                    "Content-Type": "application/x-www-form-urlencoded",
                })
                sock = connection.sock
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                sock.settimeout(remaining)
                with connection.getresponse() as response:
                    attempt["oauth_http"] = response.status
                    if response.status != 200:
                        return None
                    payload = json.loads(response_bytes(response, sock, deadline))
                token = payload["access_token"]
                expiry = payload["expires_at"]
                if (not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,8192}", token) or
                        type(expiry) is not int or expiry / 1000 <= time.time()):
                    raise ValueError("invalid_gigachat_token")
                self.token, self.expires = token, expiry / 1000
                return token
            finally:
                connection.close()
        finally:
            self.lock.release()

    def invalidate(self, token):
        with self.lock:
            if self.token == token:
                self.expires = 0


def duration(value, field_name):
    if type(value) not in (int, float) or not 0 < value <= 30:
        raise ValueError(f"{field_name} должен быть больше нуля и не больше 30 секунд")
    return value


@dataclass
class Endpoint:
    provider: str
    address: str
    path: str
    model: str
    key: str = field(repr=False)
    free: bool
    timeout: float
    reasoning_effort: Optional[str]
    openrouter: bool
    retry_at: float = 0
    requests: int = 0
    gigachat_auth: Optional[GigaChatAuth] = field(default=None, repr=False)

    @classmethod
    def from_config(cls, config):
        if not isinstance(config, dict) or set(config) - ENTRY_FIELDS:
            raise ValueError("Недопустимые поля поставщика llm")
        for field_name, pattern in (("provider", PROVIDER_ID), ("model", MODEL_ID), ("key_env", ENV_NAME)):
            value = config.get(field_name)
            if not isinstance(value, str) or not pattern.fullmatch(value):
                raise ValueError(f"Недопустимое поле llm.{field_name}")
        if type(config.get("free")) is not bool:
            raise ValueError("Поле llm.free должно быть логическим")
        url = config.get("url")
        if (not isinstance(url, str) or len(url) > 400 or not re.fullmatch(r"[!-~]+", url) or
                any(char in url for char in "\\?#")):
            raise ValueError("llm.url должен быть HTTPS-адресом Chat Completions")
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or not parsed.path or
                (parsed.port is not None and not 0 < parsed.port < 65536)):
            raise ValueError("llm.url должен быть HTTPS-адресом Chat Completions")
        provider, model = config["provider"], config["model"]
        openrouter = provider == "openrouter" or parsed.hostname == "openrouter.ai" or (
            parsed.hostname.endswith(".openrouter.ai"))
        if config["free"]:
            if parsed.hostname == "api.openai.com" or provider == "openai":
                raise ValueError("Для OpenAI API требуется явное разрешение платных запросов")
            if openrouter and model != "openrouter/free" and not model.endswith(":free"):
                raise ValueError("Для бесплатного OpenRouter нужна модель :free или openrouter/free")
        reasoning = config.get("reasoning_effort")
        if reasoning is not None and reasoning not in ("none", "minimal", "low", "medium", "high"):
            raise ValueError("Недопустимое поле llm.reasoning_effort")
        # Отсутствие секрета у одного поставщика не мешает остальным обработчикам.
        key = os.getenv(config["key_env"], "")
        if key and not re.fullmatch(r"[!-~]{1,512}", key):
            raise ValueError(f"Недопустимый ключ в переменной {config['key_env']}")
        timeout = duration(config.get("timeout", 3), "llm.timeout")
        ca_file = config.get("ca_file")
        gigachat_auth = None
        if provider == "gigachat":
            if url != GIGACHAT_URL or not config["free"] or reasoning is not None:
                raise ValueError("GigaChat поддерживает штатный HTTPS-адрес и режим физлица Freemium")
            if not isinstance(ca_file, str) or not ca_file:
                raise ValueError("Для GigaChat нужен llm.ca_file с доверенным сертификатом")
            gigachat_auth = GigaChatAuth(ca_file)
        elif "ca_file" in config:
            raise ValueError("llm.ca_file задается только для GigaChat")
        return cls(provider, parsed.netloc, parsed.path, model, key, config["free"], timeout, reasoning, openrouter,
                   gigachat_auth=gigachat_auth)

    def payload(self, prompt):
        fields = {key: prompt[key] for key in ("messages", "temperature") if key in prompt}
        fields.update(model=self.model, stream=False)
        token_key = "max_completion_tokens" if self.provider in ("groq", "openai") else "max_tokens"
        fields[token_key] = prompt["max_tokens"]
        if self.reasoning_effort is not None:
            fields["reasoning_effort"] = self.reasoning_effort
        if "response_format" in prompt and not self.gigachat_auth:
            # Общий режим JSON. Смысл и границы команды проверяет голосовой шлюз.
            fields["response_format"] = {"type": "json_object"}
        if self.openrouter and self.free:
            fields["provider"] = {"max_price": {"prompt": 0, "completion": 0, "request": 0}}
            if "response_format" in fields:
                fields["provider"]["require_parameters"] = True
        return json.dumps(fields).encode()


def retry_after(value, default):
    if not value or len(value) > 80:
        return default
    if re.fullmatch(r"[0-9]{1,9}", value):
        return max(1, int(value))
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(1, math.ceil(date.timestamp() - time.time()))
    except (AttributeError, OSError, TypeError, OverflowError, ValueError):
        return default


def rate_limits(response):
    limits = {}
    for key in RATE_HEADERS:
        value = response.getheader("X-RateLimit-" + key)
        if value and re.fullmatch(r"[0-9]{1,12}", value):
            limits[key.replace("-", "_")] = int(value)
    return limits


def response_bytes(response, sock, deadline):
    data = bytearray()
    while len(data) <= RESPONSE_BYTES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        sock.settimeout(remaining)
        chunk = response.read1(min(4096, RESPONSE_BYTES + 1 - len(data)))
        if not chunk:
            return bytes(data)
        data.extend(chunk)
    raise ValueError("response_limit")


def request(endpoint, prompt, deadline, attempt):
    now = time.monotonic()
    deadline = min(deadline, now + endpoint.timeout)
    if now >= deadline:
        attempt["reason"] = "timeout"
        return None, 0
    auth = endpoint.gigachat_auth
    connection = None
    try:
        token = auth.access_token(endpoint.key, deadline, attempt) if auth else endpoint.key
        if not token:
            status = attempt["oauth_http"]
            attempt["reason"] = "oauth_rejected"
            return None, 10 if status >= 500 or status == 429 else 300
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            raise TimeoutError
        connection = (CloudConnection(endpoint.address, timeout=timeout, context=auth.context)
                      if auth else CloudConnection(endpoint.address, timeout=timeout))
        connection.request("POST", endpoint.path, endpoint.payload(prompt), {
            "Authorization": "Bearer " + token, "Content-Type": "application/json",
        })
        sock = connection.sock
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        sock.settimeout(remaining)
        with connection.getresponse() as response:
            attempt["http"] = response.status
            limits = rate_limits(response)
            if limits:
                attempt["limits"] = limits
            if response.status != 200:
                if response.status == 400:
                    # Отказ для одного запроса не отключает поставщика для остальных реплик.
                    attempt["reason"] = "http_rejected"
                    return None, 0
                if auth and response.status == 401:
                    auth.invalidate(token)
                    attempt["reason"] = "oauth_expired"
                    return None, 0
                temporary = response.status in (408, 429) or 500 <= response.status <= 599
                attempt["reason"] = "rate_limit" if response.status == 429 else (
                    "temporary_http" if temporary else "http_rejected")
                wait = 30 if response.status == 429 else 10 if temporary else 300
                return None, retry_after(response.getheader("Retry-After"), wait)
            data = response_bytes(response, sock, deadline)
        result = json.loads(data)
        answer = result["choices"][0]["message"]["content"]
        if not isinstance(answer, str):
            raise ValueError("invalid_completion")
        if not answer.strip():
            # Пустая реплика отклоняет текущий запрос, следующий вопрос снова доступен.
            attempt["reason"] = "empty_completion"
            return None, 0
        if "response_format" in prompt:
            try:
                decision = json.loads(answer)
            except json.JSONDecodeError:
                # GigaChat может ответить обычным текстом на разговорную реплику.
                transcript = next((message["content"] for message in reversed(prompt.get("messages", ()))
                                   if message["role"] == "user"), "")
                if (endpoint.gigachat_auth is None or not isinstance(transcript, str) or not transcript.strip() or
                        is_action_request(transcript, False) or answer.lstrip().startswith(("{", "[", "```"))):
                    raise
                decision = {"steps": [], "answer": answer}
                result["choices"][0]["message"]["content"] = json.dumps(decision, ensure_ascii=False)
                data = json.dumps(result, ensure_ascii=False).encode()
            model_result(decision)
        actual_model = result.get("model")
        if isinstance(actual_model, str) and MODEL_ID.fullmatch(actual_model):
            attempt["model"] = actual_model
        attempt["reason"] = "ok"
        return data, 0
    except TimeoutError:
        attempt["reason"] = "timeout"
    except (OSError, http.client.HTTPException):
        attempt["reason"] = "transport"
    except (KeyError, IndexError, TypeError, ValueError):
        attempt["reason"] = "invalid_response"
    finally:
        if connection is not None:
            connection.close()
    return None, 10


class LlmPool:
    """Приоритет задан порядком. Каждый доступный адрес получает одну попытку."""

    def __init__(self, entries, allow_paid=False, timeout=8):
        if type(allow_paid) is not bool or not isinstance(entries, list) or not entries or len(entries) > 8:
            raise ValueError("Нужен список llm с 1–8 поставщиками и логический флаг разрешения оплаты")
        self.timeout = duration(timeout, "llm_timeout")
        endpoints = [Endpoint.from_config(entry) for entry in entries]
        self.endpoints = [endpoint for endpoint in endpoints if endpoint.free or allow_paid]
        if not self.endpoints:
            raise ValueError("Список llm не содержит разрешённых поставщиков")
        self.label = " / ".join(dict.fromkeys(endpoint.provider for endpoint in self.endpoints))

    def chat(self, prompt, trace=None, *, deadline=None):
        pool_deadline = time.monotonic() + self.timeout
        deadline = min(deadline, pool_deadline) if deadline is not None else pool_deadline
        attempts = []
        if trace is not None:
            trace["llm_attempts"] = attempts
            trace.pop("llm_provider", None)
            trace.pop("llm_model", None)
        for endpoint in self.endpoints:
            now = time.monotonic()
            if now >= deadline:
                break
            attempt = {"provider": endpoint.provider, "model": endpoint.model, "requests": endpoint.requests}
            attempts.append(attempt)
            if not endpoint.key:
                attempt["reason"] = "missing_key"
                continue
            if endpoint.retry_at > now:
                attempt.update(reason="cooldown", retry_after_s=math.ceil(endpoint.retry_at - now))
                continue
            endpoint.requests += 1
            attempt["requests"] = endpoint.requests
            data, wait = request(endpoint, prompt, deadline, attempt)
            if data is not None:
                if trace is not None:
                    trace.update(llm_provider=endpoint.provider, llm_model=attempt["model"])
                return data
            if wait:
                endpoint.retry_at = time.monotonic() + wait
                attempt["retry_after_s"] = wait
        raise RequestError(503, "llm_unavailable")
