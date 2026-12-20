"""Общение с выбранным устройством через его штатные службы."""
import hashlib
import os
import time
from urllib.parse import quote

from remote_settings import RequestError, fail
from services import ServiceError, local_request
from Messages.partner_client import PartnerClient, PartnerError

MAX_VOICE_BASE64 = (16000 * 2 * 15 + 1024 + 2) // 3 * 4


class Interactions:
    def __init__(self, base, profiles):
        self.base = base
        self.profiles = profiles

    def options(self, device, service):
        profile = self.profiles.get(device, {})
        origin = profile.get(service + "_origin")
        key = profile.get(service + "_token_env")
        token = os.environ.get(key, "") if key else ""
        ca = profile.get(service + "_ca")
        if not origin or not token:
            fail(503, "not_configured")
        return origin, {"token": token, "ca": self.base / ca if ca else None}

    def dialogue(self, device, login, text, name=None, *, voice=False, gender=None, temperament=1, snapshot=None,
                 cancel_partner=False):
        profile = self.profiles.get(device, {})
        origin, options = self.options(device, "voice")
        # Сервер назначает историю отдельно для устройства и учётной записи.
        token = hashlib.sha256(("petbox-web\0" + device + "\0" + login).encode()).hexdigest()[:32]
        name = (name or profile.get("label", device))[:24]
        headers = {}
        values = (snapshot or {}).get("values") or {}
        clock = values.get("clock_time")
        if clock and 0 <= time.time() - (snapshot.get("updated_at") or 0) <= 90:
            headers["X-PetBox-Local-Info"] = f'{clock["hour"]:02}:{clock["minute"]:02};-;-'
            headers["X-PetBox-Date"] = f'{clock["year"]:04}-{clock["month"]:02}-{clock["day"]:02}'
        place = values.get("weather_place")
        if place and place.get("name"):
            headers["X-PetBox-Place"] = quote(place["name"], safe="")
        body = {"conversation": token, "audio" if voice else "text": text,
                "name": name, "gender": gender if gender in ("male", "female") else profile.get("voice_gender", "female"),
                "temperament": temperament if type(temperament) is int and temperament in (0, 1, 2) else 1}
        if cancel_partner:
            body["cancel_partner"] = True
        return local_request(origin, "/text-voice" if voice else "/text", body=body,
                             timeout=120 if text is not None else 3, response_limit=3_000_000 if voice else None,
                             headers=headers, **options)

    def partner(self, device):
        origin, options = self.options(device, "messages")
        sender = self.profiles.get(device, {}).get("messages_id", device)
        try:
            return PartnerClient(origin, options["ca"], sender, options["token"])
        except (ValueError, OSError):
            fail(503, "not_configured")

    def cancel_partner(self, device, login):
        try:
            return self.dialogue(device, login, None, cancel_partner=True)
        except ServiceError:
            fail(503, "chat_unavailable")

    @staticmethod
    def partner_failure(error):
        if error.code == "pair_inactive":
            fail(409, "pair_inactive")
        if error.status == 404:
            fail(404, "recording")
        fail(503, "messages_unavailable")

    def history(self, device, before=0, limit=20):
        try:
            return self.partner_history(self.partner(device), before, limit)
        except PartnerError as error:
            self.partner_failure(error)

    @staticmethod
    def partner_history(client, before=0, limit=20):
        result = client.history(before, limit)
        try:
            entries = []
            for item in result["messages"]:
                entry = {key:item[key] for key in ("id", "seq", "type", "created_at", "text", "audio_id", "duration_ms", "state")}
                entry["outgoing"] = item["sender_id"] == client.device
                entries.append(entry)
            return {"messages": entries, "previous_cursor": result["previous_cursor"]}
        except (KeyError, TypeError):
            raise PartnerError("messages_unavailable") from None

    def partner_audio(self, device, identifier):
        try:
            return self.partner(device).download(identifier)
        except PartnerError as error:
            self.partner_failure(error)

    def overview(self, device, login):
        result = {"chat_available": False, "history": [], "messages": {"available": False, "paired": False}}
        try:
            history = self.dialogue(device, login, None)["history"]
            result.update(chat_available=True, history=history)
        except (ServiceError, RequestError):
            pass
        try:
            client = self.partner(device)
            pair = client.pair()
            result["messages"] = {"available": True, "paired": pair["consent"] and pair["peer_consent"],
                                  "peer": pair["peer"]}
            if result["messages"]["paired"]:
                result["messages"].update(self.partner_history(client))
        except (PartnerError, RequestError):
            pass
        return result

    def chat(self, device, login, text, name=None, gender=None, temperament=1, snapshot=None):
        if not isinstance(text, str) or not text.strip() or len(text) > 1536 or "\0" in text:
            fail(400, "invalid_text")
        try:
            text.encode("utf-8")
        except UnicodeError:
            fail(400, "invalid_text")
        try:
            return self.dialogue(device, login, text.strip(), name, gender=gender, temperament=temperament, snapshot=snapshot)
        except ServiceError:
            fail(503, "chat_unavailable")

    def voice_chat(self, device, login, audio, name=None, gender=None, temperament=1, snapshot=None):
        if not isinstance(audio, str) or not audio or len(audio) > MAX_VOICE_BASE64:
            fail(400, "invalid_wav")
        try:
            return self.dialogue(device, login, audio, name, voice=True, gender=gender,
                                 temperament=temperament, snapshot=snapshot)
        except ServiceError as error:
            if error.code == "no_speech" and error.status == 422:
                fail(422, "no_speech")
            if error.code in ("invalid_wav", "phrase_too_long") and error.status in (400, 413):
                fail(error.status, error.code)
            if error.status == 504 or str(error) == "timeout":
                fail(504, "chat_timeout")
            if error.code == "stt_failed":
                fail(503, "stt_failed")
            fail(503, "chat_unavailable")

    def message(self, device, text):
        if not isinstance(text, str) or not text.strip() or "\0" in text:
            fail(400, "invalid_text")
        text = text.strip()
        try:
            size = len(text.encode("utf-8"))
        except UnicodeError:
            fail(400, "invalid_text")
        if size > 96:
            fail(400, "message_too_long")
        try:
            return self.partner(device).send(text=text)
        except PartnerError as error:
            self.partner_failure(error)
