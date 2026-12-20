"""Клиент штатной службы личных сообщений для локальных серверных приложений."""

import base64
import http.client
import json
import os
from pathlib import Path
import secrets
import ssl
import time
from urllib.parse import urlencode, urlsplit

from local_https import LoopbackHTTPSConnection
from .message_server import MAX_PAIR_REVISION, TEXT_BYTES, WAV_BYTES, RequestError, encode, valid_id, wav_duration


class PartnerError(Exception):
    def __init__(self, code, status=None):
        super().__init__(code)
        self.code = code
        self.status = status


class PartnerClient:
    def __init__(self, origin, ca, device, token, *, timeout=4):
        parsed = urlsplit(origin)
        local_names = ("127.0.0.1", "localhost", "petbox-messages.internal")
        if (parsed.scheme not in ("http", "https") or parsed.hostname not in local_names or
                (parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost")) or
                parsed.path or parsed.query or parsed.fragment or parsed.username or not valid_id(device) or
                not isinstance(token, str) or not token):
            raise ValueError("Некорректная конфигурация личных сообщений")
        self.origin = parsed
        self.device = device
        self.authorization = "Basic " + base64.b64encode((device + ":" + token).encode()).decode("ascii")
        self.tls = ssl.create_default_context(cafile=str(ca) if ca else None) if parsed.scheme == "https" else None
        self.timeout = timeout

    @classmethod
    def from_config(cls, config, directory):
        if (not isinstance(config, dict) or set(config) != {"origin", "ca", "device", "token_env"} or
                not isinstance(config["token_env"], str) or not isinstance(config["origin"], str) or
                not isinstance(config["ca"], str)):
            raise ValueError("Ожидается partner_messages с origin, ca, device и token_env")
        token = os.environ.get(config["token_env"], "")
        if not token:
            raise ValueError("В окружении отсутствует ключ личных сообщений")
        return cls(config["origin"], Path(directory) / config["ca"], config["device"], token)

    def request(self, method, path, body=None, *, revision=None, audio=False, text_only=False,
                raw=False, response_limit=8192):
        headers = {"Authorization": self.authorization}
        if revision is not None:
            headers["X-PetBox-Pair-Revision"] = str(revision)
        if text_only:
            headers["X-PetBox-Text-Only"] = "1"
        if body is not None:
            headers["Content-Type"] = "audio/wav" if audio else "application/json"
            body = body if audio else encode(body)
        connection = (LoopbackHTTPSConnection(self.origin.hostname, self.origin.port, timeout=self.timeout,
                                               context=self.tls) if self.tls is not None else
                      http.client.HTTPConnection(self.origin.hostname, self.origin.port, timeout=self.timeout))
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            limit = response_limit if response.status in (200, 201) else 8192
            payload = response.read(limit + 1)
            if len(payload) > limit:
                raise PartnerError("messages_unavailable")
            if raw and response.status == 200:
                if response.headers.get_content_type() != "audio/wav":
                    raise PartnerError("messages_unavailable")
                return payload
            try:
                result = json.loads(payload)
            except ValueError:
                raise PartnerError("messages_unavailable") from None
            if response.status not in (200, 201):
                code = result.get("error") if isinstance(result, dict) else None
                if code in ("pair_inactive", "pair_revision", "audio_revision", "invalid_pair"):
                    raise PartnerError("pair_inactive", response.status)
                raise PartnerError("messages_unavailable", response.status)
            if not isinstance(result, dict):
                raise PartnerError("messages_unavailable")
            return result
        except (OSError, http.client.HTTPException):
            raise PartnerError("messages_unavailable") from None
        finally:
            connection.close()

    def pair(self):
        result = self.request("GET", "/pair")
        if (not valid_id(result.get("peer")) or result["peer"] == self.device or type(result.get("revision")) is not int or
                not 0 <= result["revision"] <= MAX_PAIR_REVISION or
                any(type(result.get(key)) is not bool for key in ("consent", "peer_consent"))):
            raise PartnerError("messages_unavailable")
        return result

    def history(self, before=0, limit=20):
        query = urlencode({"before":before, "limit":limit, "direction":"both"})
        return self.request("GET", "/messages?" + query, response_limit=32768)

    def download(self, identifier):
        if not valid_id(identifier):
            raise PartnerError("invalid_message", 400)
        return self.request("GET", f"/messages/{identifier}/audio", raw=True, response_limit=WAV_BYTES)

    def send(self, *, text=None, wav=None, kind="message"):
        if text is not None:
            if not isinstance(text, str) or not text.strip() or "\0" in text:
                raise PartnerError("invalid_text")
            text = text.strip()
            try:
                length = len(text.encode("utf-8"))
            except UnicodeError:
                raise PartnerError("invalid_text") from None
            if length > TEXT_BYTES:
                raise PartnerError("message_too_long")
        if kind not in ("message", "wish") or (text is None and wav is None):
            raise PartnerError("invalid_text")
        duration = 0
        if wav is not None:
            try:
                duration = wav_duration(wav)
            except RequestError:
                raise PartnerError("invalid_wav") from None
        pair = self.pair()
        if not (pair["consent"] and pair["peer_consent"]):
            raise PartnerError("pair_inactive")
        identifier = secrets.token_hex(16)
        revision = pair["revision"]
        if wav is not None:
            staged = self.request("PUT", f"/messages/{identifier}/audio", wav, revision=revision, audio=True)
            if staged.get("id") != identifier or staged.get("state") != "audio_saved":
                raise PartnerError("messages_unavailable")
        metadata = {"version": 1, "id": identifier, "type": kind, "sender_id": self.device,
                    "recipient_id": pair["peer"], "created_at": int(time.time()), "text": text,
                    "audio_id": identifier if wav is not None else None, "duration_ms": duration, "reply_to": None}
        try:
            result = self.request("POST", "/messages", metadata, revision=revision, text_only=wav is None)
            if result.get("id") != identifier or result.get("state") not in ("server_saved", "device_saved"):
                raise PartnerError("messages_unavailable")
        except PartnerError as error:
            if error.status is not None:
                raise
            # Потерянный HTTP-ответ не требует повторной отправки с новым идентификатором.
            try:
                stored = self.request("GET", f"/messages/{identifier}")
                message = stored.get("message", {})
                if (message.get("id") != identifier or message.get("sender_id") != self.device or
                        message.get("recipient_id") != pair["peer"] or
                        stored.get("state") not in ("server_saved", "device_saved")):
                    raise error
                result = stored
            except PartnerError:
                raise error
        return {"id": identifier, "peer": pair["peer"], "state": result["state"]}
