"""Запуск музыкальных, голосовых служб и обмена сообщениями PetBox."""

import argparse
from dataclasses import dataclass
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import time
from urllib.parse import urlsplit


SERVER = Path(__file__).resolve().parents[1]
TOOLS = SERVER.parent / "ESP32" / "tools"
WINDOWS = os.name == "nt"
LOOPBACK = "127.0.0.1"
LOOKUP_ROUTE = "/api/yandex/resolve"
TOKEN = re.compile(r"[A-Za-z0-9._~-]{32,128}")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Повтор поля {key}")
        result[key] = value
    return result


def read_config(path):
    try:
        config = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    except (OSError, ValueError) as error:
        raise ValueError(f"{path}: {error}") from None
    if not isinstance(config, dict):
        raise ValueError(f"{path}: ожидался объект настроек")
    return config


def section(config, key, fields=None):
    value = config.get(key)
    if not isinstance(value, dict):
        raise ValueError(f"{key} должен содержать объект настроек")
    if fields is not None and value.keys() - fields:
        raise ValueError(f"Неизвестные поля {key}: {', '.join(sorted(value.keys() - fields))}")
    return value


def string(config, key):
    value = config.get(key)
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"{key} должен содержать непустую строку")
    return value


def port(config, default):
    value = config.get("port", default)
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError("port должен быть целым числом от 1 до 65535")
    return value


def checked_path(config, key, base, *, session=False):
    path = (base / string(config, key)).resolve()
    if session:
        if not path.parent.is_dir() or (path.exists() and not path.is_file()):
            raise ValueError(f"{key}: нужен файл в существующем каталоге {path.parent}")
    elif not path.is_file():
        raise ValueError(f"{key}: файл не найден: {path}")
    return path


def executable(value, base):
    if Path(value).is_absolute() or "/" in value or "\\" in value:
        value = str((base / value).resolve())
    found = shutil.which(value)
    if not found:
        raise ValueError(f"Исполняемый файл недоступен: {value}")
    return str(Path(found).resolve())


def secret(name):
    value = os.getenv(name, "")
    if not TOKEN.fullmatch(value):
        raise ValueError(f"{name}: нужен ключ из 32–128 допустимых символов")
    return value


@dataclass
class Service:
    name: str
    command: list
    address: tuple
    cwd: Path
    environment: dict
    health_path: str = ""


def prepare_voice(voice, directory, portal_host, portal_port, portal_cert, owner_token):
    voice_script = SERVER / "VoiceGateway" / "voice_gateway.py"
    if not voice_script.is_file():
        raise ValueError(f"Не найден исходный файл службы: {voice_script}")
    voice_path = checked_path(voice, "config", directory)
    voice_config = read_config(voice_path)
    listen = section(voice_config, "listen")
    voice_host = str(ipaddress.IPv4Address(listen.get("host", LOOPBACK)))
    voice_port = port(listen, 9443)
    for key in ("cert", "key"):
        checked_path(listen, key, voice_path.parent)
    inherited_lookup = voice_config.get("music_lookup", {})
    if not isinstance(inherited_lookup, dict):
        raise ValueError("music_lookup должен содержать объект настроек")
    portal_connect_host = LOOPBACK if portal_host == "0.0.0.0" else portal_host
    lookup_url = voice.get("music_lookup_url", inherited_lookup.get(
        "url", f"https://{portal_connect_host}:{portal_port}{LOOKUP_ROUTE}"))
    if not isinstance(lookup_url, str):
        raise ValueError("music_lookup_url должен содержать HTTPS-адрес портала")
    lookup = urlsplit(lookup_url)
    if (lookup.scheme != "https" or not lookup.hostname or lookup.username is not None or
            lookup.query or lookup.fragment or lookup.path != LOOKUP_ROUTE or
            (443 if lookup.port is None else lookup.port) != portal_port):
        raise ValueError("music_lookup_url должен указывать на HTTPS-маршрут поиска запущенного портала")
    lookup_host = str(ipaddress.IPv4Address(lookup.hostname))
    if portal_host not in {"0.0.0.0", lookup_host}:
        raise ValueError("IP в music_lookup_url должен совпадать с music_portal.bind")
    lookup_ca = portal_cert
    if "music_lookup_ca" in voice:
        lookup_ca = checked_path(voice, "music_lookup_ca", directory)
    elif "ca_file" in inherited_lookup:
        lookup_ca = checked_path(inherited_lookup, "ca_file", voice_path.parent)

    default_backend = "pool" if "llm" in voice_config else "openai" if voice_config.get("cloud") is not None else "local"
    backend = voice_config.get("llm_backend", default_backend)
    if backend not in ("local", "pool", "openai"):
        raise ValueError("Для llm_backend допустимы local, pool и openai")
    model_service = None
    model_address = None
    if backend == "local":
        endpoint = urlsplit(string(voice_config, "llama_url"))
        if (endpoint.scheme != "http" or endpoint.hostname != LOOPBACK or endpoint.username is not None
                or endpoint.path != "/v1/chat/completions" or endpoint.query or endpoint.fragment
                or endpoint.port == 0):
            raise ValueError("llama_url должен указывать на HTTP API llama-server на 127.0.0.1")
        string(voice_config, "llama_model")
        model_address = (LOOPBACK, endpoint.port or 80)
        if "llama_command" in voice:
            command = voice["llama_command"]
            if not isinstance(command, list) or not command or any(
                    not isinstance(arg, str) or not arg or "\0" in arg for arg in command):
                raise ValueError("llama_command должен содержать список аргументов запуска llama-server")
            model_service = Service("llama-server", [executable(command[0], directory), *command[1:]],
                                    model_address, directory, {}, "/health")
    elif "llama_command" in voice:
        raise ValueError("llama_command доступен для llm_backend=local")
    voice_service = Service("Голосовой шлюз", [sys.executable, "-u", str(voice_script), str(voice_path)],
                            (voice_host, voice_port), voice_path.parent,
                            {"PETBOX_MUSIC_LOOKUP_URL": lookup_url, "PETBOX_MUSIC_LOOKUP_CA": str(lookup_ca),
                             "PETBOX_MUSIC_OWNER_TOKEN": owner_token})
    lookup_tls = ssl.create_default_context(cafile=str(lookup_ca))
    return model_service, voice_service, model_address, lookup_tls, (lookup_host, portal_port)


def prepare(path):
    config = read_config(path)
    fields = {"vkapi", "music_portal", "voice_gateway", "messages", "startup_timeout"}
    if config.keys() - fields:
        raise ValueError(f"Неизвестные поля: {', '.join(sorted(config.keys() - fields))}")
    directory = path.parent
    vk = section(config, "vkapi", {"session", "port", "executable"})
    portal = section(config, "music_portal", {"bind", "port", "cert", "key", "session", "media_origin", "ffmpeg",
                                               "yandex_assistant_url", "yandex_assistant_settings"})
    timeout = config.get("startup_timeout", 180)
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise ValueError("startup_timeout должен быть целым числом от 1 до 3600 секунд")

    vk_port = port(vk, 9446)
    vk_session = checked_path(vk, "session", directory, session=True)
    vk_dir = SERVER / "VKAPI"
    build = None
    if "executable" in vk:
        vk_executable = executable(string(vk, "executable"), directory)
    else:
        cargo = executable("cargo", directory)
        manifest = vk_dir / "Cargo.toml"
        target = vk_dir / "target"
        build = [cargo, "build", "--release", "--locked", "--manifest-path", str(manifest),
                 "--target-dir", str(target)]
        vk_executable = str(target / "release" / ("petbox-vkapi.exe" if WINDOWS else "petbox-vkapi"))

    portal_host = str(ipaddress.IPv4Address(portal.get("bind", "0.0.0.0")))
    portal_port = port(portal, 9445)
    portal_cert = checked_path(portal, "cert", directory)
    portal_key = checked_path(portal, "key", directory)
    portal_session = checked_path(portal, "session", directory, session=True)
    if vk_session == portal_session:
        raise ValueError("VKAPI и Яндекс Музыке нужны отдельные файлы сессий")
    owner_token = secret("PETBOX_MUSIC_OWNER_TOKEN")
    device_token = secret("PETBOX_MUSIC_DEVICE_TOKEN")
    vk_token = secret("PETBOX_VKAPI_TOKEN")
    if len({owner_token, device_token, vk_token}) != 3:
        raise ValueError("Владельцу, колонке и VKAPI нужны разные ключи")
    portal_script = TOOLS / "music_portal.py"
    if not portal_script.is_file():
        raise ValueError(f"Не найден исходный файл службы: {portal_script}")
    portal_command = [sys.executable, "-u", str(portal_script), "--bind", portal_host,
                      "--port", str(portal_port), "--cert", str(portal_cert), "--key", str(portal_key),
                      "--session", str(portal_session), "--vkapi-origin", f"http://{LOOPBACK}:{vk_port}"]
    assistant_fields = {"yandex_assistant_url", "yandex_assistant_settings"}
    if assistant_fields & portal.keys():
        if not assistant_fields <= portal.keys():
            raise ValueError("Для Music Assistant нужны локальный URL и файл настроек отдельного профиля")
        portal_command += ["--yandex-assistant-url", string(portal, "yandex_assistant_url"),
                           "--yandex-assistant-settings", str(checked_path(portal, "yandex_assistant_settings", directory))]
    if "media_origin" in portal:
        ffmpeg = string(portal, "ffmpeg") if "ffmpeg" in portal else "ffmpeg"
        portal_command += ["--media-origin", string(portal, "media_origin"), "--ffmpeg", executable(ffmpeg, directory)]
    elif "ffmpeg" in portal:
        raise ValueError("Для ffmpeg требуется music_portal.media_origin")

    services = [
        Service("VKAPI", [vk_executable], (LOOPBACK, vk_port), vk_dir,
                {"PETBOX_VKAPI_TOKEN": vk_token, "PETBOX_VKAPI_PORT": str(vk_port),
                 "PETBOX_VKAPI_SESSION": str(vk_session)}),
        Service("Музыкальный портал", portal_command, (portal_host, portal_port), directory,
                {"PETBOX_VKAPI_TOKEN": vk_token, "PETBOX_MUSIC_OWNER_TOKEN": owner_token,
                 "PETBOX_MUSIC_DEVICE_TOKEN": device_token}),
    ]
    model_address = external_model = lookup_tls = lookup_address = None
    if "voice_gateway" in config:
        voice = section(config, "voice_gateway", {"config", "llama_command", "music_lookup_url", "music_lookup_ca"})
        model_service, voice_service, model_address, lookup_tls, lookup_address = prepare_voice(
            voice, directory, portal_host, portal_port, portal_cert, owner_token)
        if model_service:
            services.insert(0, model_service)
        else:
            external_model = model_address
        services.append(voice_service)
    if "messages" in config:
        messages = section(config, "messages", {"config"})
        messages_path = checked_path(messages, "config", directory)
        messages_config = read_config(messages_path)
        messages_listen = section(messages_config, "listen")
        messages_host = str(ipaddress.IPv4Address(messages_listen.get("host", LOOPBACK)))
        messages_port = port(messages_listen, 9443)
        for key in ("cert", "key"):
            checked_path(messages_listen, key, messages_path.parent)
        checked_path(section(messages_config, "mqtt"), "ca", messages_path.parent)
        messages_script = SERVER / "Messages" / "message_server.py"
        services.append(Service("Личные сообщения", [sys.executable, "-u", str(messages_script),
                                                       str(messages_path)],
                                (messages_host, messages_port), messages_path.parent, {}))
    addresses = [(service.name, *service.address) for service in services if service.name != "llama-server"]
    if model_address:
        addresses.append(("llama-server", *model_address))
    for index, (name, host, number) in enumerate(addresses):
        for other, other_host, other_port in addresses[:index]:
            if number == other_port and (host == other_host or "0.0.0.0" in (host, other_host)):
                raise ValueError(f"Общий порт {number} у служб {other} и {name}")
    return build, services, external_model, lookup_tls, lookup_address, timeout


def accepting(address, health_path=""):
    host, number = address
    host = LOOPBACK if host == "0.0.0.0" else host
    if health_path:
        connection = http.client.HTTPConnection(host, number, timeout=0.25)
        try:
            connection.request("GET", health_path)
            return connection.getresponse().status == 200
        except (OSError, http.client.HTTPException):
            return False
        finally:
            connection.close()
    try:
        with socket.create_connection((host, number), timeout=0.25):
            return True
    except OSError:
        return False


class Supervisor:
    def __init__(self):
        self.children = []
        self.stopping = False

    def start(self, name, command, cwd, overrides):
        env = os.environ.copy()
        env.update(overrides)
        group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {"start_new_session": True}
        print(f"Запуск: {name}", flush=True)
        try:
            process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, **group)
        except OSError as error:
            raise RuntimeError(f"{name}: не удалось запустить процесс ({error})") from None
        self.children.append((name, process))
        return process

    def check(self):
        for name, process in self.children:
            status = process.poll()
            if status is not None:
                raise RuntimeError(f"{name}: процесс завершился с кодом {status}")

    def wait_ready(self, name, address, timeout, health_path=""):
        limit = time.monotonic() + timeout
        while not self.stopping:
            self.check()
            if accepting(address, health_path):
                return
            if time.monotonic() >= limit:
                host, number = address
                raise RuntimeError(f"{name}: служба не ответила на {host}:{number}{health_path} за {timeout} с")
            time.sleep(0.1)

    def stop(self):
        for _, process in reversed(self.children):
            if process.poll() is not None:
                continue
            try:
                if WINDOWS:
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    os.killpg(process.pid, signal.SIGTERM)
            except OSError:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
        deadline = time.monotonic() + 5
        for _, process in reversed(self.children):
            try:
                process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                if WINDOWS:
                    process.kill()
                else:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                process.wait()

    def run(self, build, services, external_model, lookup_tls, lookup_address, timeout):
        for service in services:
            if accepting(service.address):
                host, number = service.address
                raise RuntimeError(f"{service.name}: адрес {host}:{number} уже занят")
        if external_model:
            self.wait_ready("Внешний llama-server", external_model, timeout)
        if build and not self.stopping:
            name = "Сборка VKAPI (Cargo)"
            process = self.start(name, build, SERVER / "VKAPI", {})
            while process.poll() is None and not self.stopping:
                time.sleep(0.1)
            if self.stopping:
                return
            self.children.pop()
            if process.returncode:
                raise RuntimeError(f"{name}: код {process.returncode}")
        for service in services:
            if self.stopping:
                return
            self.check()
            if service.name == "Голосовой шлюз":
                try:
                    with socket.create_connection(lookup_address, timeout=3) as connection:
                        with lookup_tls.wrap_socket(connection, server_hostname=lookup_address[0]):
                            pass
                except OSError as error:
                    raise RuntimeError(f"Голосовой шлюз не сможет подключиться к HTTPS-порталу: {error}") from None
            self.start(service.name, service.command, service.cwd, service.environment)
            self.wait_ready(service.name, service.address, timeout, service.health_path)
        if not self.stopping:
            self.check()
            print("Службы PetBox запущены.", flush=True)
        while not self.stopping:
            time.sleep(0.2)
            if not self.stopping:
                self.check()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path, help="общий JSON-файл настроек")
    parser.add_argument("--check", action="store_true", help="проверка настроек без запуска")
    args = parser.parse_args()
    if sys.version_info < (3, 10):
        parser.exit(1, "PetBox требует Python 3.10 или новее. Текущая версия {}.\n".format(sys.version.split()[0]))
    supervisor = Supervisor()

    def stop(_signal, _frame):
        supervisor.stopping = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    if WINDOWS:
        signal.signal(signal.SIGBREAK, stop)
    try:
        settings = prepare(args.config.resolve())
        if args.check:
            print("Настройки запуска PetBox проверены.")
        else:
            supervisor.run(*settings)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"PetBox: {error}", file=sys.stderr)
        return 1
    finally:
        supervisor.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
