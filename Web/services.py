"""Локальные адаптеры штатных сервисов, без доступа к их секретам из браузера."""
import base64
import http.client
import json
import os
from pathlib import Path
import ssl
import sys
import time
from urllib.parse import urlsplit

server_root = str(Path(__file__).resolve().parents[1])
if server_root not in sys.path:
    sys.path.append(server_root)
from local_https import LoopbackHTTPSConnection

class ServiceError(Exception):
    def __init__(self, message, *, status=None, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def read_json(path):
    with path.open(encoding="utf-8-sig") as file:
        return json.load(file)


def local_request(origin, path, *, token=None, ca=None, audio=False, body=None,
                  username="petbox", timeout=3, headers=None, statuses=(200,), response_limit=None):
    parsed = urlsplit(origin)
    local_names = ("127.0.0.1", "localhost", "petbox-voice.internal", "petbox-messages.internal", "petbox-musya.internal")
    if (parsed.scheme not in ("http", "https") or parsed.hostname not in local_names or
            (parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost")) or
            parsed.path or parsed.query or parsed.fragment or parsed.username):
        raise ValueError("Ожидается локальный адрес службы")
    headers = dict(headers or {})
    if token:
        headers["Authorization"] = "Basic " + base64.b64encode((username + ":" + token).encode()).decode("ascii")
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode("utf-8")
    connection = (LoopbackHTTPSConnection(parsed.hostname, parsed.port, timeout=timeout,
                  context=ssl.create_default_context(cafile=str(ca) if ca else None)) if parsed.scheme == "https"
                  else http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout))
    try:
        connection.request("POST" if body is not None else "GET", path, body=body, headers=headers)
        response = connection.getresponse()
        if response.status not in statuses:
            code = None
            try:
                error = json.loads(response.read(4096))
                if isinstance(error, dict) and isinstance(error.get("error"), str):
                    code = error["error"]
            except ValueError:
                pass
            raise ServiceError("upstream_" + str(response.status), status=response.status, code=code)
        limit = response_limit if response_limit is not None else (2_000_000 if audio else 1_000_000)
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ServiceError("response_size")
        return data if audio else json.loads(data)
    except TimeoutError:
        raise ServiceError("timeout") from None
    except (OSError, http.client.HTTPException, ValueError):
        raise ServiceError("unavailable") from None
    finally:
        connection.close()


def voice_configuration(path):
    """Отражение только известных безопасных полей конфигурации."""
    source = read_json(path)
    cloud = source.get("cloud", {})
    stt = source.get("stt_backend", cloud.get("stt_backend", "vosk"))
    llm = source.get("llm_backend", "pool" if "llm" in source else "openai" if cloud else "local")
    tts = source.get("tts_backend", "command")
    piper = source.get("piper", {})
    result = {
        "stt": {"backend": stt, "fallback": source.get("cloud_stt_fallback"),
                "corroboration": source.get("cloud_stt_corroboration")},
        "llm": {"backend": llm, "providers": []},
        "tts": {"backend": tts},
    }
    if stt == "groq":
        result["stt"]["model"] = source.get("groq_stt", {}).get("model")
    elif stt in ("gigaam", "vosk"):
        result["stt"]["model"] = Path(source.get(stt + "_model", "")).name
    elif stt == "cloud":
        result["stt"]["model"] = cloud.get("stt_model")
    if llm == "pool":
        result["llm"]["providers"] = [
            {key: item[key] for key in ("provider", "model", "free", "timeout") if key in item}
            for item in source.get("llm", []) if isinstance(item, dict)]
    else:
        result["llm"]["model"] = source.get("llama_model") if llm == "local" else cloud.get("chat_model")
    if tts == "piper":
        result["tts"].update({key: Path(piper[key]).name for key in ("female", "male") if key in piper})
        result["tts"]["rate"] = piper.get("rate", 1)
        if (source.get("silero") or {}).get("male"):
            result["tts"].update(backend="piper/silero", male="Silero Eugene")
    return result


class Services:
    def __init__(self, base, profiles):
        from interactions import Interactions
        self.base = base
        self.profiles = profiles
        self.interactions = Interactions(base, profiles)

    def voice(self, device):
        options = self.profiles.get(device, {})
        result = {"available": False, "configuration": None,
                  "presets": options.get("voice_presets", []), "events": [], "status": None}
        try:
            if options.get("voice_status"):
                result["configuration"] = read_json(self.base / options["voice_status"])
        except (OSError, ValueError, TypeError):
            result["configuration_error"] = True
        origin = options.get("voice_monitor")
        if origin:
            try:
                monitor = local_request(origin, "/events")
                result.update(available=True, status=monitor.get("status"), model=monitor.get("model"),
                              events=monitor.get("events", []))
            except ServiceError:
                result["error"] = "Голосовой шлюз не отвечает"
        return result

    def recording(self, device, event):
        origin = self.profiles.get(device, {}).get("voice_monitor")
        if not origin:
            raise ServiceError("not_configured")
        return local_request(origin, "/audio/" + str(event), audio=True)

    def music(self, device):
        options = self.profiles.get(device, {})
        origin, key = options.get("music_origin"), options.get("music_token_env")
        token = os.environ.get(key, "") if key else ""
        if not origin or not token:
            return {"available": False, "providers": {}}
        try:
            return {"available": True, "providers": local_request(origin, "/device/providers", token=token,
                    ca=self.base / options["music_ca"] if options.get("music_ca") else None)}
        except ServiceError:
            return {"available": False, "providers": {}, "error": "Музыкальный портал не отвечает"}

    def disconnect_music(self, device, provider):
        options = self.profiles.get(device, {})
        origin, key = options.get("music_origin"), options.get("music_token_env")
        token = os.environ.get(key, "") if key else ""
        if not origin or not token:
            raise ServiceError("not_configured")
        return local_request(origin, "/device/disconnect", token=token, body={"provider": provider},
                             ca=self.base / options["music_ca"] if options.get("music_ca") else None)

    def diagnostics(self, device, snapshot):
        updated = snapshot.get("updated_at")
        voice = self.voice(device)
        music = self.music(device)
        now = int(time.time())
        return [
            {"name": "Удалённые настройки", "available": bool(updated and now - updated <= 90),
             "detail": "Снимок получен" if updated else "Снимок ещё не получен"},
            {"name": "Голосовой шлюз", "available": voice["available"],
             "detail": voice.get("error", "Локальный монитор доступен" if voice["available"] else "Монитор не настроен")},
            {"name": "Музыкальный портал", "available": music["available"],
             "detail": music.get("error", "Портал отвечает" if music["available"] else "Портал не настроен")},
        ]
